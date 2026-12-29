#!/usr/bin/env python3
"""Six real business journeys for full-profile live acceptance.

ODP-BUSINESS-LIVE-E2E-COVERAGE-001.

``check_live_e2e_gate.py`` proves the deployed *runtime* (release binding,
persistence, provider posture, models, worker, audit) and, for the dev-only
``dev-admin`` scope, the platform-administrator password session. Neither is
business acceptance: no business role signs in, no business record changes,
nothing is read back. This module is the missing half. It drives six business
journeys through the deployed Web origin exactly as signed-in business users
would -- password form, sealed session cookie, BFF proxy -- and writes one
receipt that ``check_live_e2e_gate.py`` requires before it may claim *full
product acceptance*.

The six journeys (``JOURNEY_IDS``):

* ``operations`` -- a Store Ops issue workflow transition (operations manager),
  durable readback, audit.
* ``growth`` -- a PriceOps plan lifecycle action (pricing manager) and an AdLift
  incrementality job (marketing manager) whose durable job receipt must reach
  ``succeeded``.
* ``expansion`` -- a NetPlan scenario with real candidate options and model /
  solver provenance: solve, submit, the disclosure the network workspace renders
  (modelled and *unmodelled* constraint classes such as lease/schedule facts),
  and a distinct named approver's decision carrying the approval receipt.
* ``governance`` -- a business approval decision (not user administration).
* ``franchise`` -- a franchisee reads only its own store (ABAC) and submits a
  field report; a foreign store is refused.
* ``intake`` -- an assisted listing intake from an approved source or manual
  assisted entry is decided and read back; a blocked-source submission is
  rejected by policy (refused without persistence, or durably quarantined with
  the policy recorded and no retrieval).

Every journey shares one fail-closed skeleton:

1. **Preflight before any business write or worker/provider trigger.** The
   immutable admitted manifest is loaded and its digest recomputed; the sealed
   release profile -- never the caller's ``ODP_RELEASE_PROFILE`` -- decides the
   scope, and a ``dev-admin`` manifest is ``NOT_ADMITTED`` for full acceptance.
   The served runtime must report the exact release SHA and the sealed profile.
   A scope authorization must bind this exact release and manifest digest and
   name the tenant, actors, records, allowed actions, the bodies of every write
   (authored by the named authorizer, never generated here) and, where
   required, the named approval. Each actor signs in through the Web password
   form, reads its actual account/tenant/roles from the authenticated self
   principal surface, and must be refused platform user administration, so a
   ``platform_admin`` account can never stand in for a business role. The
   authorized record is read and must be live (no fixture/seed/mock marker)
   with its provenance. Until all of that holds the HTTP wrapper refuses every
   business mutation, so a refused preflight provably sent zero business
   writes and zero worker/provider triggers; the receipt counts say so.
2. **Negative probes.** A foreign-tenant record must be refused, and a real
   account holding a role *without* the permission (``denied`` actor) must be
   refused the journey's first write while the record stays unchanged. For
   ``operations`` a refusal alone proves nothing, because an issue that does not
   exist is answered with the same 404: the owning tenant's own operations manager
   (``foreign_reader``) must be served that very issue before and after the refusal.
3. **Write -> durable readback -> audit / terminal outcome.** Each write has
   its own correlation id; the readback must show the same record in a
   different state; the audit log must hold an event for every write; async
   work must reach ``succeeded``.

A missing credential, scope, record, model, source or named approval is
``BLOCKED`` naming the dependency -- never skipped, never green. A live
misbehaviour (tenant leak, authorization bypass, lost write, missing audit) is
``FAILED``. The runner exits 0 only when every selected journey ``PASSED``.

Nothing here may run against a live environment from this task: the live
execution belongs to ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001 once its admission
actually exists. Offline regressions live in
``tests/e2e/test_live_business_journeys.py`` and are not live acceptance.

``--evidence-class SIMULATED`` runs the same journeys in the controlled Dev
simulation tenant. It is a bounded permission to execute, never admission: the
sealed manifest must be ``dev-admin``, the served API and Web identity must match
it exactly, and the API must report the profile as valid, which it only does when
its own deployment is ``dev`` (``apps/api/oday_api/runtime_mode.py``). Only
``SIMULATED_TENANT_ID`` is accepted. Every actor's tenant, roles, invitation and
acceptance are read back through the deployed identity API and judged by
``shared.identity.invitation_provenance`` before any write is armed. The platform
administrator that performs those reads can never fill a business slot. Governance and
operations also have an account in the foreign tenant: only that tenant's own administrator
(``ODP_DEV_FOREIGN_ADMIN_USERNAME`` / ``ODP_DEV_FOREIGN_ADMIN_PASSWORD``) may read that
account back, and neither administrator's rows are ever used for the other tenant. Labels,
scope claims and environment variables supply none of these facts. LIVE still
needs the ``full`` profile, and SIMULATED can never claim full acceptance.

Secrets come from named environment variables and are never written: no
password, bearer token, cookie or session value appears in the receipt.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from shared.identity.invitation_provenance import (  # noqa: E402
    SIMULATED_AUDIT_ROLES,
)
from shared.identity.invitation_provenance import (  # noqa: E402
    verify_business_invitation_provenance as _verify_business_invitation_provenance,
)

LIVE_DATA_GATE = ROOT / "delivery_toolchain" / "e2e" / "check_live_production_data.py"
LIVE_E2E_GATE = ROOT / "delivery_toolchain" / "e2e" / "check_live_e2e_gate.py"
DEFAULT_OUTPUT = ROOT / ".odp_data" / "live-e2e-gate" / "business-journeys-receipt.json"
DEFAULT_SIMULATED_OUTPUT_NAME = "business-journeys-simulated-receipt.json"
DEFAULT_SIMULATED_OUTPUT = DEFAULT_OUTPUT.with_name(DEFAULT_SIMULATED_OUTPUT_NAME)
_CANONICAL_DEFAULT_OUTPUT = DEFAULT_OUTPUT
_CANONICAL_DEFAULT_SIMULATED_OUTPUT = DEFAULT_SIMULATED_OUTPUT
RUNNER_PATH = "delivery_toolchain/e2e/live_business_journeys.py"

RECEIPT_KIND = "odp.live-business-journeys"
# v3 makes evidence class and runner identity required at the full gate.
RECEIPT_SCHEMA_VERSION = 3
EVIDENCE_LIVE = "LIVE"
EVIDENCE_SIMULATED = "SIMULATED"
EVIDENCE_CLASSES = (EVIDENCE_LIVE, EVIDENCE_SIMULATED)
SCOPE_KIND = "odp.live-business-journey-scope"
SCOPE_SCHEMA_VERSION = 2

API_URL_ENV = "ODP_LIVE_E2E_API_URL"
WEB_URL_ENV = "ODP_LIVE_E2E_WEB_URL"
EXPECTED_SHA_ENV = "ODAY_RELEASE_SHA"
MANIFEST_DIGEST_ENV = "ODP_RELEASE_MANIFEST_DIGEST"
RELEASE_MANIFEST_ENV = "ODP_RELEASE_MANIFEST_PATH"
RELEASE_PROFILE_ENV = "ODP_RELEASE_PROFILE"
API_TRANSPORT_TOKEN_ENV = "ODP_API_INVOKER_TOKEN"
SCOPE_ENV = "ODP_LIVE_JOURNEY_SCOPE_PATH"
RECEIPT_ENV = "ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"

RELEASE_PROFILE_FULL = "full"
RELEASE_PROFILE_DEV_ADMIN = "dev-admin"
# ODP-CORE-OPS-RELEASE-PROFILE-001: known so a core-ops manifest binds and is
# then reported NOT_ADMITTED (it claims no model readiness), never unknown.
RELEASE_PROFILE_CORE_OPS = "core-ops"
KNOWN_RELEASE_PROFILES = frozenset(
    {RELEASE_PROFILE_FULL, RELEASE_PROFILE_DEV_ADMIN, RELEASE_PROFILE_CORE_OPS}
)

STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"
STATUS_BLOCKED = "BLOCKED"
STATUS_NOT_ADMITTED = "NOT_ADMITTED"

SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DENIED_STATUSES = frozenset({401, 403})
#: A foreign-tenant / foreign-store record must be refused. 404 is accepted
#: because a tenant-isolated repository legitimately answers "not in your
#: tenant" as "not found"; it is never accepted for the actor's own record.
CROSS_TENANT_REFUSALS = frozenset({403, 404, 422})
CROSS_TENANT_EXPORT_REFUSALS = frozenset({403, 404})
#: ``get_issue`` answers another tenant's issue with 404 and a refused scope with 403.
CROSS_TENANT_ISSUE_REFUSALS = frozenset({403, 404})
AUTH_PATHS = frozenset({"/login", "/auth/logout", "/auth/session"})
#: The platform user-administration surface. A business actor must be refused
#: here; an account served it holds platform administration grants and may
#: not stand in for a business role.
USER_ADMIN_PROBE_PATH = "/api/v1/operator/users"
PRINCIPAL_PATH = "/api/v1/auth/principal"
RELEASE_IDENTITY_PATH = "/api/v1/platform/release-identity"
IDENTITY_AUDIT_PATH = "/api/v1/operator/users/audit-trail"

#: The one tenant a SIMULATED run may touch (the controlled Dev simulation tenant).
SIMULATED_TENANT_ID = "d4fe5181-da2c-5438-bd12-230036ea6f59"
#: The dev-admin account ``check_live_e2e_gate.py`` already signs in with. A
#: SIMULATED run uses it only to read users and their identity audit trail.
IDENTITY_READER_USERNAME_ENV = "ODP_DEV_ADMIN_USERNAME"
IDENTITY_READER_PASSWORD_ENV = "ODP_DEV_ADMIN_PASSWORD"
#: The foreign tenant's own administrator, read-only and only for the slots of that tenant.
FOREIGN_IDENTITY_READER_USERNAME_ENV = "ODP_DEV_FOREIGN_ADMIN_USERNAME"
FOREIGN_IDENTITY_READER_PASSWORD_ENV = "ODP_DEV_FOREIGN_ADMIN_PASSWORD"
PRICEOPS_AUDIT_EVENTS = {
    "submit": "priceops.submitted.v1",
    "approve": "priceops.approved.v1",
    "activate": "priceops.activated.v1",
    "simulate": "priceops.simulated.v1",
    "optimize": "priceops.optimized.v1",
}
PRICEOPS_DEFAULT_REASONS: Mapping[str, str] = {
    "submit": "submitted for pilot approval",
    "simulate": "demand and margin simulation",
    "optimize": "constrained price optimization",
    "activate": "price treatment executed",
}
#: apps/api/app/routes/netplan.py default submit reason when omitted/blank.
NETPLAN_SUBMIT_DEFAULT_REASON = "submitted for network planning approval"
#: ``ApprovalRecord.to_dict`` of modules/priceops/domain/pricing.py: the root of
#: the approve response and one row of the plan's served ``approvals``.
PRICEOPS_APPROVAL_FIELDS = (
    "decision_id",
    "plan_id",
    "actor_id",
    "decision",
    "decision_reason",
    "approved_at",
    "policy_version",
)
#: Price action -> (the plan GET key of its stored result, the result's own
#: time). simulate and optimize reply with the result at the root; activate
#: replies with ``ActivationResult``, whose ``execution`` is the stored result.
PRICEOPS_RESULTS: Mapping[str, tuple[str, str]] = {
    "simulate": ("simulation", "generated_at"),
    "optimize": ("optimization", "optimized_at"),
    "activate": ("execution", "executed_at"),
}
#: modules/priceops/infrastructure/oss_optimizer.py
PRICEOPS_PRODUCTION_SOLVER_VERSION = "priceops-optuna-cvxpy-v1"
PRICEOPS_PRODUCTION_EXECUTION_MODE = "production_oss"
#: solver/pricing/constraints.py, written into every new ApprovalRecord.
PRICEOPS_POLICY_VERSION = "brand-pricing-policy-v1"
#: The only way ``VALID_TRANSITIONS`` (modules/priceops/domain/pricing.py) leads
#: to a status this journey can act on. ``stop`` ends a plan; nothing leaves it.
PRICEOPS_NEXT_STATUS: Mapping[str, str] = {
    "candidate": "simulated",
    "simulated": "optimized",
    "optimized": "pending_approval",
    "pending_approval": "approved_for_pilot",
    "approved_for_pilot": "active",
    "active": "observing",
    "observing": "evaluated",
    "evaluated": "adjust",
    "adjust": "simulated",
}
#: The only binding fields whose native contract is a list. Every other bound
#: identifier, correlation id or status is one string and is never matched by
#: list membership.
MULTI_VALUED_BINDING_FIELDS = frozenset(
    {
        "modelledConstraintClasses",
        "unmodelledConstraintClasses",
        "modelled_constraint_classes",
        "unmodelled_constraint_classes",
    }
)
#: Upstream owner of each write's platform audit event, named when the served
#: event lacks evidence the journey needs. The runner never fills the gap.
PLATFORM_AUDIT_OWNERS: Mapping[str, str] = {
    "transition": "apps/api/app/routes/operator_modules/store_ops.py",
    "price_action": "apps/api/app/routes/priceops.py",
    "adlift_job": "apps/api/app/routes/adlift.py",
    "solve": "apps/api/app/routes/operator_modules/network_rebalance.py",
    "submit": "apps/api/app/routes/netplan.py",
    "decide": "apps/api/app/routes/netplan.py",
    "export_evidence_package": "apps/api/app/routes/operator_modules/governance.py",
    "report": "apps/api/app/routes/operator_modules/shell.py",
}
#: Native quarantine trail: (from, to, service principal, permission). Writers:
#: canonical_intakes_sql.submit, native_intake_start, native_intake_identity and
#: native_intake_source_policy. Only the two policy readers record a
#: source-policy version; only the submitter's own step has no job/principal.
NATIVE_POLICY_QUARANTINE_TRAIL: tuple[tuple[str | None, str, str | None, str, bool], ...] = (
    (None, "SUBMITTED", None, "intake.create", False),
    ("SUBMITTED", "CHECKING_IDENTITY", "native-intake-start", "intake.process", False),
    (
        "CHECKING_IDENTITY",
        "CHECKING_SOURCE_POLICY",
        "native-intake-identity",
        "source_policy.evaluate",
        True,
    ),
    (
        "CHECKING_SOURCE_POLICY",
        "QUARANTINED",
        "native-intake-source-policy",
        "intake.quarantine",
        True,
    ),
)
#: Native ``source_policy_state`` -> ``reason_code`` recorded by
#: ``native_intake_source_policy_rules.evaluate_native_source_policy`` when
#: quarantining a submission.
NATIVE_POLICY_QUARANTINE_REASON_CODES: Mapping[str, frozenset[str]] = {
    "SOURCE_BLOCKED": frozenset({"SOURCE_ACCESS_BLOCKED"}),
    "POLICY_UNKNOWN": frozenset(
        {
            "SOURCE_ENABLEMENT_UNVERIFIED",
            "SOURCE_ASSOCIATION_UNVERIFIED",
            "SOURCE_APPROVAL_UNVERIFIED",
            "SOURCE_RETRIEVAL_LIMITS_UNVERIFIED",
            "SOURCE_POLICY_UNKNOWN",
        }
    ),
}
#: Served listing facts retained to prove the intake decision's target.
INTAKE_TARGET_FIELDS = (
    "id",
    "tenantId",
    "sourceId",
    "status",
    "snapshotId",
    "sourceEvidence",
    "rentPerMonth",
    "areaPing",
    "floor",
)
#: ``INTAKE_STAGES`` of modules/external_data/application/assisted_intake.py.
INTAKE_STAGES = frozenset(
    {
        "SUBMITTED",
        "CHECKING_IDENTITY",
        "CHECKING_SOURCE_POLICY",
        "AWAITING_ASSISTED_ENTRY",
        "RETRIEVING",
        "PARSING",
        "MATCHING",
        "NEEDS_REVIEW",
        "READY",
        "QUARANTINED",
        "FAILED",
    }
)
#: The match verdict kept in the receipt. The signals and the summary describe
#: other listings in free text: the runner checks the signals, neither is kept.
INTAKE_MATCH_FIELDS = ("targetListingId", "outcome", "outcomeLabel", "confidence")
INTAKE_MATCH_SIGNALS = ("agreeingSignals", "contradictingSignals")
#: Target listing field -> the intake field ``decide_intake`` writes into it.
INTAKE_FACT_FIELDS: Mapping[str, str] = {
    "rentPerMonth": "rent",
    "areaPing": "areaPing",
    "floor": "floor",
}
#: All that ``decide_intake`` may change on the intake itself; the submission
#: (parsed and corrected fields, address, source, custody) stays as it was read.
#: ``retryAvailable`` is no stored fact: only a read adds it, so the decision's
#: receipt never has it, and it follows the case's job and the reader's grant.
INTAKE_DECISION_FIELDS = frozenset(
    {"stage", "matchResult", "auditEvents", "version", "updatedAt", "retryAvailable"}
)
#: Listing fields the run compares but the receipt never keeps. The flag says
#: that ``mask_listing`` withheld the URL, as ``mask_intake`` does on the intake.
INTAKE_LISTING_SOURCE_FIELDS = (
    "address", "sourceUrl", "sourceUrl_masked", "sourceListingId", "heatZoneId",
)
#: ``ASSISTED_ENTRY_REQUIRED_FIELDS`` of assisted_intake.py, needed by ``create``.
INTAKE_REQUIRED_FIELDS = ("address", "rent", "areaPing")
AUDIT_EVENTS_PATH = "/api/v1/audit/events"
#: ``event_type`` of the API's RBAC allow/deny decisions (shared/audit/policy.py).
SECURITY_EVENT_TYPE = "security.authorization"
#: The issue fields a Store Ops transition may change.
OPERATIONS_CORE_KEYS: tuple[str, ...] = (
    "issue.status",
    "issue.severity",
    "issue.storeId",
    "issue.ownerRoleId",
    "issue.ownerName",
    "issue.slaDueAt",
    "issue.relatedGrowthId",
)
DURABLE_AUDIT_SOURCES = frozenset({"platform", "durable-readback"})
NETPLAN_FEASIBLE_SOLVER_STATUSES = frozenset({"optimal", "feasible"})
NETPLAN_PRODUCTION_SOLVER_VERSION = "netplan-ortools-cp-sat-v3"
NETPLAN_PRODUCTION_EXECUTION_MODE = "production_oss"
ADLIFT_MODEL_VERSION = "adlift-statsmodels-matched-did-v2"
ADLIFT_FEATURE_VERSION = "matched-control-view-v1"
ADLIFT_PRODUCTION_EXECUTION_MODE = "production_oss"
ADLIFT_PRODUCTION_LIBRARY = "statsmodels"
#: How the AdLift POST answered, always kept beside the job. Only a synchronous
#: reply carries its report, and then all of this evidence is required.
ADLIFT_POST_SYNCHRONOUS = "synchronous"
ADLIFT_POST_ASYNCHRONOUS = "asynchronous"
ADLIFT_POST_REPORT_FIELDS = (
    "post_report_count", "post_report_campaign_ids", "post_report_provenance",
)
#: The job status each kind of reply carries; any other one is neither.
ADLIFT_POST_MODES: Mapping[str, str] = {
    "succeeded": ADLIFT_POST_SYNCHRONOUS,
    "queued": ADLIFT_POST_ASYNCHRONOUS,
    "running": ADLIFT_POST_ASYNCHRONOUS,
}
#: What a write's reply says, if it says it at all, when the write was fresh: the
#: routes' own ``created`` and the replay markers of the API and the console.
FRESH_WRITE_MARKERS: Mapping[str, bool] = {
    "created": True,
    "idempotent_replay": False,
    "idempotentReplay": False,
    "replayed": False,
}
STORE_OPS_ISSUE_SEVERITIES = frozenset({"low", "medium", "high", "critical"})
STORE_OPS_ENVELOPE_FIELDS = frozenset(
    {"issueId", "issueTitle", "storeId", "storeName", "actorRoleId", "actorName"}
)
STORE_OPS_SUBMISSION_ALLOWED_FIELDS: Mapping[str, frozenset[str]] = {
    "triage": frozenset(
        {
            "severity",
            "category",
            "evidenceStrength",
            "decision",
            "observationWindow",
            "needEvidence",
            "demoFastForward",
            "notes",
        }
    ),
    "assign": frozenset({"ownerRoleId", "ownerName", "slaDueAt", "handoffNote"}),
    "actions": frozenset(
        {
            "actionType",
            "title",
            "instructions",
            "checklistItems",
            "needEvidence",
            "requiresApproval",
            "observationWindow",
            "remoteRestartAuditNote",
        }
    ),
    "field-report": frozenset(
        {
            "reportedBy",
            "observedAt",
            "summary",
            "checklistStatus",
            "attachmentNames",
            "blocker",
        }
    ),
    "outcome": frozenset(
        {
            "outcome",
            "impactSummary",
            "evidenceSummary",
            "closeIssue",
            "followUpTarget",
            "followUpAction",
        }
    ),
    "escalate": frozenset({"target", "urgency", "reason", "requestedOutcome", "notifyOwner"}),
    "transfer": frozenset(
        {"targetRoleId", "targetOwnerName", "reason", "handoffNote", "keepWatching"}
    ),
}
STORE_OPS_REASON_FIELDS: Mapping[str, tuple[str, ...]] = {
    "triage": ("notes",),
    "assign": ("handoffNote",),
    "actions": ("instructions", "remoteRestartAuditNote", "title"),
    "field-report": ("summary",),
    "outcome": ("impactSummary",),
    "escalate": ("reason",),
    "transfer": ("reason", "handoffNote"),
}
#: ``modules/opsboard/domain/store_ops_reviews.py`` persisted record contract.
STORE_OPS_REVIEW_BASE_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "issueId",
        "storeId",
        "actorSubjectId",
        "actorName",
        "actorRoleId",
        "actorEvidence",
        "recordedAt",
        "correlationId",
        "workflowAuditId",
        "auditEventId",
        "sourceIssueUpdatedAt",
        "evidenceIds",
        "submission",
    }
)
STORE_OPS_WORKFLOW_FIXED_FIELDS: Mapping[str, Mapping[str, Any]] = {
    "triage": {"clockAdvanced": False},
    "assign": {"assigneeIdentityStatus": "not_verified"},
    "actions": {
        "executionStatus": "not_executed",
        "approvalRequestStatus": "not_created",
    },
    "field-report": {
        "reporterIdentityStatus": "not_verified",
        "attachmentEvidenceStatus": "not_verified",
    },
    "escalate": {
        "notificationStatus": "not_sent",
        "routingStatus": "not_dispatched",
    },
    "transfer": {
        "assigneeIdentityStatus": "not_verified",
        "watchSubscriptionStatus": "not_created",
    },
    "camera-purpose": {},
}
STORE_OPS_CAMERA_PURPOSE_SUBMISSION_FIELDS: frozenset[str] = frozenset(
    {
        "purpose",
        "cameraLocation",
        "timeWindow",
        "retentionHours",
        "privacyAcknowledged",
        "auditNote",
    }
)
STORE_OPS_REPLY_REVIEW_SUBMISSION_FIELDS: frozenset[str] = frozenset(
    {"channel", "decision", "draftReply", "reviewerNote", "publishAfterApproval"}
)
#: Actor slots a journey may use. ``denied`` is always required.
ACTOR_SLOTS = (
    "primary", "approver", "marketer", "exporter", "foreign_exporter", "foreign_reader", "denied"
)
#: Slots filled by an account of the foreign tenant.
FOREIGN_ACTOR_SLOTS = frozenset({"foreign_exporter", "foreign_reader"})


def _slot_expected_tenant(
    tenant_id: str | None, foreign_tenant_id: str | None, slot: str
) -> str | None:
    """Return the authorized tenant UUID for ``slot``."""
    return foreign_tenant_id if slot in FOREIGN_ACTOR_SLOTS else tenant_id

#: Keys a receipt must never carry, at any depth.
FORBIDDEN_RECEIPT_KEYS = frozenset(
    {
        "password",
        "token",
        "bearer",
        "cookie",
        "cookies",
        "set-cookie",
        "authorization",
        "session",
        "secret",
    }
)

DEPENDENCY_ACTIONS: Mapping[str, str] = {
    "release": (
        "Point the runner at the immutable admitted manifest of the deployed release and "
        "its digest (ODP_RELEASE_MANIFEST_PATH / ODP_RELEASE_MANIFEST_DIGEST)."
    ),
    "release-profile": (
        "Full business acceptance needs a release admitted under the full profile; a "
        "dev-admin or core-ops manifest is never upgraded by the caller's "
        "ODP_RELEASE_PROFILE."
    ),
    "scope-authorization": (
        "Provide the journey scope authorization bound to this exact release SHA and "
        "manifest digest (tenant, actors, records, allowed actions, write bodies)."
    ),
    "business-credential": (
        "Provision the named business account for this journey actor and expose its "
        "password through the journey credential environment variables."
    ),
    "business-role": (
        "Sign in with an account that holds the journey's business role; platform_admin "
        "is never promoted into a business role."
    ),
    "business-data": (
        "The authorized record is missing, not live, or lacks provenance; bind the "
        "journey scope to a real record in the authorized tenant."
    ),
    "model": (
        "The journey depends on production model/solver provenance that is not present; "
        "publish and approve it before claiming the journey."
    ),
    "source": (
        "The intake journey needs an approved listing source or authorized manual "
        "assisted entry, and a blocked-source probe, in scope."
    ),
    "named-approval": (
        "The journey requires a named business approval reference and a distinct approver account."
    ),
    "tenant-isolation": (
        "A foreign-tenant or foreign-store record was served; restore tenant/ABAC "
        "binding before any release."
    ),
    "authorization": (
        "An account without the permission was allowed to write; restore RBAC before any release."
    ),
    "business-write": "The business write was refused or failed; inspect the API response.",
    "durable-readback": (
        "The write did not survive a fresh read; restore the durable repository binding."
    ),
    "audit": "No durable audit event was found for the write's correlation id.",
    "worker": "The journey's durable job never reached a successful terminal state.",
    "disclosure": (
        "The disclosure the workspace renders (modelled/unmodelled constraint classes, "
        "model provenance, approval receipt) was missing."
    ),
    "policy": "The policy rejection was not enforced, or it retrieved/persisted listing data.",
    "data-binding": "A fixture/mock/seed surrogate reached a live business response.",
    "web": "The deployed Web origin or its BFF proxy is not usable.",
}

#: Dependencies meaning "the admission is not there" (BLOCKED), as opposed to
#: "the live system misbehaved" (FAILED).
BLOCKING_DEPENDENCIES = frozenset(
    {
        "release",
        "release-profile",
        "scope-authorization",
        "business-credential",
        "business-role",
        "business-data",
        "model",
        "source",
        "named-approval",
        "web",
    }
)


def _load_surrogate_scanner() -> Callable[[Any], list[str]]:
    """Share the fixture/seed marker vocabulary with the live data gate."""

    spec = importlib.util.spec_from_file_location(
        "odp_check_live_production_data_journeys", LIVE_DATA_GATE
    )
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise RuntimeError(f"cannot load surrogate marker vocabulary from {LIVE_DATA_GATE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.find_surrogate_values


find_surrogate_values = _load_surrogate_scanner()


# ---------------------------------------------------------------------------
# HTTP surface (shape-compatible with check_live_e2e_gate.HttpClient)
# ---------------------------------------------------------------------------


class Response(Protocol):
    status: int
    payload: dict[str, Any]
    cookies: dict[str, str]
    error: str

    @property
    def failed(self) -> bool: ...


class HttpClient(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> Response: ...


class PreflightViolation(RuntimeError):
    """A business mutation was attempted before preflight completed."""


@dataclass
class RequestLedger:
    """Counts what a journey actually sent, so a receipt can prove zero writes."""

    business_writes: int = 0
    worker_triggers: int = 0
    auth_requests: int = 0
    reads: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "business_writes": self.business_writes,
            "worker_or_provider_triggers": self.worker_triggers,
            "auth_requests": self.auth_requests,
            "reads": self.reads,
        }


class LedgerHttp:
    """Wraps the Web client; refuses business mutations until preflight passed."""

    def __init__(self, inner: HttpClient, ledger: RequestLedger) -> None:
        self._inner = inner
        self._ledger = ledger
        self.writes_armed = False

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        worker_trigger: bool = False,
    ) -> Response:
        verb = method.upper()
        bare = urllib.parse.urlsplit(path).path
        if bare in AUTH_PATHS:
            self._ledger.auth_requests += 1
        elif verb in MUTATING_METHODS:
            if not self.writes_armed:
                raise PreflightViolation(f"business write before preflight: {verb} {bare}")
            self._ledger.business_writes += 1
            if worker_trigger:
                self._ledger.worker_triggers += 1
        else:
            self._ledger.reads += 1
        return self._inner.request(
            verb,
            path,
            authenticated=False,
            body=body,
            headers=headers,
            follow_redirects=False,
        )


# ---------------------------------------------------------------------------
# Journey specification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """One HTTP step.

    ``path`` and ``body_overrides`` values are templates over the journey
    variables: ``{record.<key>}`` / ``{foreign.<key>}`` from the scope,
    ``{write.<key>.<field>}`` from the scope's authorized writes and
    ``{captured.<name>}`` from earlier ``capture`` rules.
    """

    name: str
    method: str
    path: str
    actor: str = "primary"
    #: Key in ``scope.writes`` whose ``body`` is sent. Bodies are authored by
    #: the named scope authorizer, never generated by this runner.
    body_from: str = ""
    body_overrides: Mapping[str, str] = field(default_factory=dict)
    expect: frozenset[int] = frozenset({200})
    worker_trigger: bool = False
    idempotent: bool = False
    #: name -> dotted path in the response payload.
    capture: Mapping[str, str] = field(default_factory=dict)
    #: Captured authoritative resource version required by this existing command.
    #: Collection creation has no If-Match precondition.
    if_match_capture: str = ""
    #: dotted paths that must be present and non-empty in the response.
    required: tuple[str, ...] = ()
    #: Expected platform audit event type prefix for this write. Matched only
    #: against business events in ``/api/v1/audit/events`` carrying this
    #: write's unique correlation id; ``security.authorization`` decisions never
    #: count as the business audit.
    audit_event: str = ""
    #: response path -> template the write response must echo, binding the
    #: write to the authorized record and action (e.g. ``approvalId``).
    response_bindings: Mapping[str, str] = field(default_factory=dict)
    #: response paths that must be non-empty lists (a real business payload,
    #: not an empty job).
    nonempty_lists: tuple[str, ...] = ()
    #: (RBAC action, resource type) the product's own route guard records as
    #: ``security.authorization`` for this request.
    authorization: tuple[str, str] = ("", "")
    #: Authorized write action -> RBAC action, for a route that depends on it.
    authorization_actions: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class JobSpec:
    """Durable async work started by a write and polled to a terminal status.

    ``succeeded`` alone is not the business outcome: a worker that had nothing
    to do also succeeds. The terminal job payload must carry the business
    result (``result_required`` / ``result_nonempty`` / ``result_bindings``)
    and, after it, the durable result read (``result_read``) must serve that
    result for the authorized record with its provenance.
    """

    id_capture: str
    path: str
    status_path: str = "status"
    actor: str = "primary"
    #: paths on the terminal job payload that must be present and non-empty.
    result_required: tuple[str, ...] = ()
    #: paths on the terminal job payload that must be non-empty lists.
    result_nonempty: tuple[str, ...] = ()
    #: path on the terminal job payload -> template it must contain/equal.
    result_bindings: Mapping[str, str] = field(default_factory=dict)
    #: durable read of the produced result, after the job is terminal.
    result_read: Step | None = None
    result_read_required: tuple[str, ...] = ()
    result_read_bindings: Mapping[str, str] = field(default_factory=dict)
    #: path on the durable result whose value identifies the result record.
    result_id_path: str = ""
    #: ``captured`` name of the result id read before the write; the durable
    #: result must be a new one.
    previous_result_capture: str = ""


@dataclass(frozen=True)
class PolicySpec:
    """Native admission followed by durable, pre-retrieval policy quarantine.

    SUBMITTED is only admission. A generic HTTP refusal is not source-policy
    proof; the existing worker must record its actual blocked/unknown decision.
    """

    submit: Step
    readback_path: str
    quarantine_stage: str
    blocked_policies: frozenset[str]


@dataclass(frozen=True)
class UiStep:
    """One browser step of the live program: ``click``, ``visible`` or ``text``.

    ``selector`` is a ``data-testid`` (template); ``text`` (template) must be
    contained in the element for ``text`` steps.
    """

    action: str
    selector: str
    text: str = ""


UI_STEP_ACTIONS = frozenset({"click", "visible", "text"})


@dataclass(frozen=True)
class UiCheckSpec:
    """A real browser assertion against the deployed Web workspace.

    It runs between two writes (``after_write``), so the journey proves the
    user actually *sees* the outcome (e.g. the NetPlan disclosure after the
    solve) before the next decision is taken. The live Playwright program
    signs in through the password form and asserts the steps against the
    deployed data; it never intercepts a request (no ``page.route``).
    """

    name: str
    after_write: str
    actor: str
    #: Workspace URL (template) the browser opens.
    url: str
    steps: tuple[UiStep, ...]


@dataclass(frozen=True)
class DomainAuditSpec:
    """A durable business audit trail served by the record's own read model.

    The governance service records its decisions in its own durable audit
    trail (``auditRows``), not in the platform audit log. The row must be new
    (absent before the write) and must name the authorized record.
    """

    write: str
    #: Path of the audit row list on the read/readback payload.
    list_path: str
    #: row field -> template the new row must carry.
    match: Mapping[str, str]
    id_field: str = "id"
    #: Label of the trail in the receipt (``event_type`` of the audit ref).
    event_type: str = ""


@dataclass(frozen=True)
class JourneySpec:
    journey_id: str
    title: str
    #: The Web workspace the user works in (the selector of record).
    selector: str
    #: actor slot -> business roles the authorized account is expected to hold.
    actor_roles: Mapping[str, frozenset[str]]
    #: X-Operator-Role persona for operator-console routes ("" for domain routes).
    operator_role: str
    required_records: tuple[str, ...]
    required_foreign: tuple[str, ...]
    #: write key -> allowed ``action`` values the scope may authorize.
    writes_allowed: Mapping[str, frozenset[str]]
    read: Step
    writes: tuple[Step, ...]
    readback: Step
    cross_tenant: Step
    record_id_path: str
    state_paths: tuple[str, ...]
    provenance_paths: tuple[str, ...]
    #: ``scope.records`` key the served record id must equal.
    record_key: str = ""
    #: Paths where the served record carries its own tenant; each must equal
    #: the authorized tenant before any write is armed.
    tenant_paths: tuple[str, ...] = ()
    #: read path -> template the served record must equal (record binding).
    record_bindings: Mapping[str, str] = field(default_factory=dict)
    #: write key -> body field that must equal the authorized action.
    action_fields: Mapping[str, str] = field(default_factory=dict)
    #: write key -> (actions, body field, minimum length): a reason the real
    #: service requires for those actions (refused as 422 otherwise).
    reason_rules: Mapping[str, tuple[frozenset[str], str, int]] = field(default_factory=dict)
    #: write key -> body fields that must be non-empty lists.
    body_nonempty: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: path -> (allowed values, dependency) the read record must satisfy.
    allowed_values: Mapping[str, tuple[frozenset[str], str]] = field(default_factory=dict)
    model_provenance_paths: tuple[str, ...] = ()
    requires_named_approval: bool = False
    job: JobSpec | None = None
    #: keys that must *exist* on the readback (an empty list is a disclosure).
    disclosure_keys: tuple[str, ...] = ()
    #: paths that must be present and non-empty on the readback.
    readback_required: tuple[str, ...] = ()
    #: readback path -> template the readback must equal.
    readback_bindings: Mapping[str, str] = field(default_factory=dict)
    domain_audit: DomainAuditSpec | None = None
    actor_operator_roles: Mapping[str, str] = field(default_factory=dict)
    policy: PolicySpec | None = None
    extra_reads: tuple[Step, ...] = ()
    ui_checks: tuple[UiCheckSpec, ...] = ()

    def operator_role_for(self, actor: str) -> str:
        return self.actor_operator_roles.get(actor, self.operator_role)

    @property
    def actors(self) -> tuple[str, ...]:
        used = {"primary", "denied"}
        used.update(step.actor for step in self.writes)
        used.update(step.actor for step in self.extra_reads)
        used.update(check.actor for check in self.ui_checks)
        if self.job is not None:
            used.add(self.job.actor)
        return tuple(slot for slot in ACTOR_SLOTS if slot in used)

    @property
    def granted_actors(self) -> tuple[str, ...]:
        """Actors whose business grant must be proven before writes are armed."""

        return tuple(slot for slot in self.actors if slot != "denied")

    def env_prefix(self, actor: str = "primary") -> str:
        base = f"ODP_LIVE_JOURNEY_{self.journey_id.upper()}"
        return base if actor == "primary" else f"{base}_{actor.upper()}"

    def all_paths(self) -> list[str]:
        steps = [self.read, *self.writes, self.readback, self.cross_tenant, *self.extra_reads]
        if self.policy is not None:
            steps.append(self.policy.submit)
        paths = [step.path for step in steps]
        if self.job is not None:
            paths.append(self.job.path)
            if self.job.result_read is not None:
                paths.append(self.job.result_read.path)
        if self.policy is not None:
            paths.append(self.policy.readback_path)
        return paths


V1 = "/api/v1"


def _write(name: str, method: str, path: str, **kwargs: Any) -> Step:
    return Step(name=name, method=method, path=path, body_from=name, idempotent=True, **kwargs)


JOURNEYS: tuple[JourneySpec, ...] = (
    JourneySpec(
        journey_id="operations",
        title="Store Ops issue workflow transition",
        selector="/operator?ws=store",
        actor_roles={
            "primary": frozenset({"operations_manager"}),
            "foreign_reader": frozenset({"operations_manager"}),
            "denied": frozenset({"regional_supervisor", "franchisee", "pricing_manager"}),
        },
        operator_role="ops-lead",
        required_records=("issue_id",),
        required_foreign=("issue_id",),
        writes_allowed={
            "transition": frozenset(
                {"triage", "assign", "actions", "field-report", "outcome", "escalate", "transfer"}
            ),
        },
        read=Step(
            "read_issue",
            "GET",
            f"{V1}/operator/store-ops/issues/{{record.issue_id}}",
            capture={"issue_store_id": "issue.storeId"},
            authorization=("view", "operator_console"),
        ),
        writes=(
            _write(
                "transition",
                "POST",
                f"{V1}/operator/store-ops/issues/{{record.issue_id}}/{{write.transition.action}}",
                required=("issue.id", "issue.storeId", "issue.tenantId", "auditEvent.id"),
                response_bindings={
                    "issue.id": "{record.issue_id}",
                    "issue.storeId": "{captured.issue_store_id}",
                    "issue.tenantId": "{tenant_id}",
                },
                capture={"workflow_audit_id": "auditEvent.id"},
                audit_event="operator.store_ops.issue_transition",
                authorization=("create", "intervention"),
            ),
        ),
        readback=Step(
            "readback_issue", "GET", f"{V1}/operator/store-ops/issues/{{record.issue_id}}"
        ),
        cross_tenant=Step(
            "foreign_issue", "GET", f"{V1}/operator/store-ops/issues/{{foreign.issue_id}}"
        ),
        # The owning tenant reads the same issue, so the refusal is of a record that exists.
        extra_reads=(
            Step(
                "read_foreign_issue",
                "GET",
                f"{V1}/operator/store-ops/issues/{{foreign.issue_id}}",
                actor="foreign_reader",
                required=("issue.id", "issue.tenantId", "issue.storeId"),
                authorization=("view", "operator_console"),
            ),
        ),
        record_id_path="issue.id",
        record_key="issue_id",
        tenant_paths=("issue.tenantId",),
        state_paths=(
            "issue.status",
            "issue.severity",
            "issue.storeId",
            "issue.ownerRoleId",
            "issue.ownerName",
            "issue.slaDueAt",
            "issue.relatedGrowthId",
            "issue.workflowRecords",
            "issue.outcomeReviews",
            "issue.replyReviews",
        ),
        provenance_paths=("issue.id", "issue.storeId", "issue.status"),
    ),
    JourneySpec(
        journey_id="growth",
        title="PriceOps plan action and AdLift incrementality job",
        selector="/operator?ws=growth&gtab=priceops",
        actor_roles={
            "primary": frozenset({"pricing_manager"}),
            "marketer": frozenset({"marketing_manager"}),
            "denied": frozenset({"marketing_manager", "operations_manager"}),
        },
        operator_role="",
        required_records=("plan_id", "campaign_id"),
        required_foreign=("plan_id",),
        writes_allowed={
            "price_action": frozenset({"submit", "approve", "activate", "simulate", "optimize"}),
            "adlift_job": frozenset({"incrementality"}),
        },
        read=Step(
            "read_plan",
            "GET",
            f"{V1}/priceops/plans/{{record.plan_id}}",
            authorization=("view", "priceops"),
        ),
        extra_reads=(
            Step(
                "read_adlift_report",
                "GET",
                f"{V1}/adlift/reports/{{record.campaign_id}}",
                actor="marketer",
                required=(
                    "report_id",
                    "report_version",
                    "campaign_id",
                    "model_version",
                    "feature_version",
                    "source_snapshot_ids",
                    "treatment_store_ids",
                ),
                response_bindings={"campaign_id": "{record.campaign_id}"},
                capture={
                    "previous_report_id": "report_id",
                    "previous_report_version": "report_version",
                    "previous_treatment_store_ids": "treatment_store_ids",
                },
                authorization=("view", "adlift"),
            ),
        ),
        body_nonempty={"adlift_job": ("campaigns",)},
        writes=(
            _write(
                "price_action",
                "POST",
                f"{V1}/priceops/plans/{{record.plan_id}}/{{write.price_action.action}}",
                required=("plan_id", "audit_event_id", "correlation_id"),
                response_bindings={
                    "plan_id": "{record.plan_id}",
                    "correlation_id": "{correlation.price_action}",
                },
                capture={"price_action_audit_event_id": "audit_event_id"},
                audit_event="priceops.plan_",
                authorization=("", "priceops"),
                authorization_actions={
                    "submit": "create", "approve": "approve", "activate": "execute",
                    "simulate": "execute", "optimize": "execute",
                },
            ),
            _write(
                "adlift_job",
                "POST",
                f"{V1}/adlift/incrementality-jobs",
                actor="marketer",
                expect=frozenset({200, 202}),
                worker_trigger=True,
                capture={"adlift_job_id": "job_id", "adlift_audit_event_id": "audit_event_id"},
                required=("job_id", "audit_event_id", "correlation_id"),
                response_bindings={"correlation_id": "{correlation.adlift_job}"},
                audit_event="adlift.incrementality_evaluated",
                authorization=("create", "adlift"),
            ),
        ),
        readback=Step("readback_plan", "GET", f"{V1}/priceops/plans/{{record.plan_id}}"),
        cross_tenant=Step("foreign_plan", "GET", f"{V1}/priceops/plans/{{foreign.plan_id}}"),
        record_id_path="plan_id",
        record_key="plan_id",
        tenant_paths=("tenant_id",),
        state_paths=(
            "status", "status_history", "items", "created_by", "approvals",
            *(stored for stored, _ in PRICEOPS_RESULTS.values()),
        ),
        provenance_paths=("plan_id", "tenant_id", "status", "items"),
        job=JobSpec(
            id_capture="adlift_job_id",
            path=f"{V1}/adlift/incrementality-jobs/{{captured.adlift_job_id}}",
            actor="marketer",
            result_required=(
                "reports[campaign_id={record.campaign_id}].report_id",
                "reports[campaign_id={record.campaign_id}].report_version",
                "reports[campaign_id={record.campaign_id}].campaign_id",
                "reports[campaign_id={record.campaign_id}].model_version",
                "reports[campaign_id={record.campaign_id}].feature_version",
                "reports[campaign_id={record.campaign_id}].source_snapshot_ids",
                "reports[campaign_id={record.campaign_id}].treatment_store_ids",
                "reports[campaign_id={record.campaign_id}].generated_at",
            ),
            result_nonempty=("reports",),
            result_bindings={"job_id": "{captured.adlift_job_id}"},
            result_read=Step(
                "durable_adlift_report",
                "GET",
                f"{V1}/adlift/reports/{{record.campaign_id}}",
                actor="marketer",
            ),
            result_read_required=(
                "report_id",
                "report_version",
                "campaign_id",
                "model_version",
                "feature_version",
                "source_snapshot_ids",
                "treatment_store_ids",
                "generated_at",
            ),
            result_read_bindings={
                "campaign_id": "{record.campaign_id}",
                "report_id": "{captured.adlift_report_id}",
            },
            result_id_path="report_id",
            previous_result_capture="previous_report_id",
        ),
    ),
    JourneySpec(
        journey_id="expansion",
        title="NetPlan solve, disclosure and named approval",
        selector="/operator?ws=network",
        actor_roles={
            "primary": frozenset({"executive"}),
            "approver": frozenset({"executive"}),
            "denied": frozenset({"marketing_manager", "pricing_manager"}),
        },
        operator_role="",
        required_records=(
            "scenario_id",
            "rebalance_store_id",
            "modelled_class",
            "unmodelled_class",
        ),
        required_foreign=("scenario_id",),
        writes_allowed={
            "solve": frozenset({"solve"}),
            "submit": frozenset({"submit"}),
            "decide": frozenset({"approved"}),
        },
        action_fields={"decide": "decision"},
        reason_rules={"decide": (frozenset({"approved"}), "reason", 1)},
        requires_named_approval=True,
        read=Step(
            "read_scenario",
            "GET",
            f"{V1}/netplan/scenarios/{{record.scenario_id}}",
            capture={
                "scenario_model_version": "model_version",
                "scenario_feature_version": "feature_version",
                "scenario_solver_version": "solver_version",
            },
            authorization=("view", "netplan"),
        ),
        extra_reads=(Step(
            "read_rebalance_projection", "GET", f"{V1}/operator/network-rebalance",
            required=("stores[id={record.rebalance_store_id}].canonicalNetPlanScenarioIds",),
            response_bindings={
                "stores[id={record.rebalance_store_id}].status": "avmready",
                "stores[id={record.rebalance_store_id}].storeId": "{record.rebalance_store_id}",
            },
            capture={
                "rebalance_scenario_ids": "stores[id={record.rebalance_store_id}].canonicalNetPlanScenarioIds",
                "previous_solve_completed_at": "stores[id={record.rebalance_store_id}].netPlanJob.completedAt",
            },
            authorization=("view", "listing"),
        ),),
        writes=(
            _write(
                "solve", "POST",
                f"{V1}/operator/network-rebalance/stores/{{record.rebalance_store_id}}/netplan/solve",
                worker_trigger=True,
                authorization=("update", "listing"),
                required=(
                    "store.netPlanJob.completedAt",
                    "store.netPlanScenarios[id={record.scenario_id}].id",
                    "correlationId",
                ),
                response_bindings={
                    "store.id": "{record.rebalance_store_id}",
                    "store.storeId": "{record.rebalance_store_id}",
                    "store.netPlanJob.id": "{record.scenario_id}",
                    "store.netPlanScenarios[id={record.scenario_id}].modelledConstraintClasses": "{record.modelled_class}",
                    "store.netPlanScenarios[id={record.scenario_id}].unmodelledConstraintClasses": "{record.unmodelled_class}",
                    "correlationId": "{correlation.solve}",
                },
                capture={"solve_completed_at": "store.netPlanJob.completedAt"},
                audit_event="rebalance.netplan.solved",
            ),
            _write(
                "submit",
                "POST",
                f"{V1}/netplan/scenarios/{{record.scenario_id}}/submit",
                authorization=("create", "netplan"),
                required=(
                    "scenario_id",
                    "tenant_id",
                    "status",
                    "selected_candidate_id",
                    "model_version",
                    "audit_event_id",
                    "correlation_id",
                ),
                response_bindings={
                    "scenario_id": "{record.scenario_id}",
                    "tenant_id": "{tenant_id}",
                    "status": "pending_approval",
                    "selected_candidate_id": "{record.scenario_id}",
                    "model_version": "{captured.scenario_model_version}",
                    "correlation_id": "{correlation.submit}",
                },
                capture={"submit_audit_event_id": "audit_event_id"},
                audit_event="netplan.submitted",
            ),
            _write(
                "decide",
                "POST",
                f"{V1}/netplan/scenarios/{{record.scenario_id}}/decide",
                authorization=("approve", "netplan"),
                actor="approver",
                body_overrides={"approval_receipt_id": "{approval_ref}", "actor_id": "{account.approver}"},
                required=("approval_id", "scenario_id", "audit_event_id", "correlation_id"),
                response_bindings={
                    "scenario_id": "{record.scenario_id}",
                    "correlation_id": "{correlation.decide}",
                },
                capture={"approval_id": "approval_id", "decide_audit_event_id": "audit_event_id"},
                audit_event="netplan.approved",
            ),
        ),
        readback=Step(
            "readback_scenario",
            "GET",
            f"{V1}/netplan/scenarios/{{record.scenario_id}}",
            authorization=("view", "netplan"),
        ),
        cross_tenant=Step(
            "foreign_scenario", "GET", f"{V1}/netplan/scenarios/{{foreign.scenario_id}}"
        ),
        record_id_path="scenario_id",
        record_key="scenario_id",
        tenant_paths=("tenant_id",),
        ui_checks=(
            UiCheckSpec(
                name="netplan_disclosure",
                after_write="solve",
                actor="primary",
                url="/operator?ws=network&tab=rebalance",
                steps=(
                    UiStep("click", "rebalance-card-{record.rebalance_store_id}"),
                    UiStep("visible", "rebalance-netplan-{record.rebalance_store_id}"),
                    UiStep("attribute", "rebalance-netplan-{record.rebalance_store_id}", "{captured.solve_completed_at}"),
                    UiStep("visible", "rebalance-scenario-{record.scenario_id}"),
                    UiStep("visible", "scenario-disclosure-{record.scenario_id}"),
                    UiStep(
                        "text",
                        "scenario-modelled-classes-{record.scenario_id}",
                        "{record.modelled_class}",
                    ),
                    UiStep(
                        "text",
                        "scenario-unmodelled-classes-{record.scenario_id}",
                        "{record.unmodelled_class}",
                    ),
                ),
            ),
        ),
        state_paths=(
            "correlation_id",
            "status",
            "status_history",
            "options_by_entity",
            "selected_candidate_id",
            "model_version",
            "feature_version",
            "solver_version",
            "solve.scenario_id",
            "solve.model_version",
            "solve.problem_hash",
            "solve.is_stale",
            "solve.solved_at",
            "solve.result.solver_status",
            "solve.result.solver_version",
            "solve.result.infeasible",
            "solve.result.modelled_constraint_classes",
            "solve.result.unmodelled_constraint_classes",
            "solve.execution_metadata.mode",
            "solve.execution_metadata.model_version",
            "solve.execution_metadata.feature_version",
            "solve.execution_metadata.engines.authoritative.contract_version",
            "solve.execution_metadata.engines.authoritative.status",
            "solve.execution_metadata.lease_admissibility",
            "approval_disclosure_readiness",
            "approvals",
        ),
        provenance_paths=("scenario_id", "tenant_id", "status", "options_by_entity"),
        model_provenance_paths=("model_version", "feature_version", "solver_version"),
        disclosure_keys=(
            "solve.result.modelled_constraint_classes",
            "solve.result.unmodelled_constraint_classes",
            "approvals[approval_id={captured.approval_id}].modelled_constraint_classes",
            "approvals[approval_id={captured.approval_id}].unmodelled_constraint_classes",
        ),
        readback_required=(
            "solve.result",
            "solve.scenario_id",
            "solve.model_version",
            "model_version",
            "selected_candidate_id",
            "approvals[approval_id={captured.approval_id}].approval_id",
        ),
        readback_bindings={
            "status": "approved",
            "selected_candidate_id": "{record.scenario_id}",
            "solve.scenario_id": "{record.scenario_id}",
            "solve.model_version": "{captured.scenario_model_version}",
            "model_version": "{captured.scenario_model_version}",
            "approvals[approval_id={captured.approval_id}].actor_id": "{account.approver}",
            "approvals[approval_id={captured.approval_id}].approval_principal_id": "{account.approver}",
            "approvals[approval_id={captured.approval_id}].approval_receipt_id": "{approval_ref}",
            "approvals[approval_id={captured.approval_id}].scenario_id": "{record.scenario_id}",
            "approvals[approval_id={captured.approval_id}].decision": "approved",
            "approvals[approval_id={captured.approval_id}].reason": "{write.decide.reason}",
            "approvals[approval_id={captured.approval_id}].modelled_constraint_classes": "{record.modelled_class}",
            "approvals[approval_id={captured.approval_id}].unmodelled_constraint_classes": "{record.unmodelled_class}",
        },
    ),
    # Canonical owners for the governance journey:
    # - Decision: apps/api/app/routes/operator_modules/governance.py
    #   (GET /operator/governance/snapshot, POST /operator/governance/decisions).
    # - Evidence export (formal operator route backed by GeneralSiteScoreRetainedExport):
    #   apps/api/app/routes/operator_modules/governance.py
    #   (POST /operator/governance/evidence-package, GET /operator/governance/evidence-packages)
    #   writing into and reading back from the exact same durable retained store
    #   and audit trail as apps/api/app/routes/audit.py
    #   (GET /audit/evidence/exports, GET /audit/evidence/sources,
    #   GET /audit/evidence/ledger, POST /audit/evidence/export, durable
    #   audit.evidence_export.v1 in GET /audit/events).
    # Explicit prerequisites (no RBAC relaxation; SIMULATED provenance admits the
    # audit roles for the two exporter slots only, see _slot_audit_roles):
    # - Completed same-tenant SiteScore decision (records.evidence_decision_id)
    #   and foreign-tenant decision (foreign.evidence_decision_id).
    # - Independent exporter actor (distinct from primary/denied, non-admin)
    #   holding auditor or compliance_officer with NO decision roles, plus
    #   operator_console:VIEW, sitescore:VIEW, HIGHLY_RESTRICTED clearance, and
    #   tenant-wide candidate ABAC scope on the canonical SiteScore evidence owner
    #   (required so GET /audit/evidence/ledger proves complete observer coverage).
    #   In shared/auth/rbac.py auditor grants audit:EXPORT and operator_console:VIEW
    #   but no sitescore:VIEW, and compliance_officer grants audit:EXPORT only, so
    #   neither suffices alone: site_reviewer adds both VIEW grants. It holds no
    #   intervention:APPROVE, so it cannot take the governance decision.
    JourneySpec(
        journey_id="governance",
        title="Business approval decision and canonical audit evidence export (not user administration)",
        selector="/operator?ws=govern",
        actor_roles={
            "primary": frozenset({"operations_manager", "executive"}),
            "exporter": frozenset({"auditor", "compliance_officer"}),
            "foreign_exporter": frozenset({"auditor", "compliance_officer"}),
            "denied": frozenset({"expansion_user", "marketing_manager"}),
        },
        operator_role="ops-lead",
        actor_operator_roles={"exporter": "", "foreign_exporter": ""},
        required_records=("approval_id", "evidence_decision_id"),
        required_foreign=("approval_id", "evidence_decision_id"),
        writes_allowed={
            "decision": frozenset({"approve", "return", "reject"}),
            "export_evidence_package": frozenset({"export"}),
        },
        reason_rules={"decision": (frozenset({"return", "reject"}), "reason", 10)},
        domain_audit=DomainAuditSpec(
            write="decision",
            list_path="auditRows",
            match={
                "category": "approval", "correlationId": "{correlation.decision}",
                "actor": "{account.primary}", "action": "{governance.audit_action}",
                "entityRef": "{captured.governance_entity_ref}",
            },
            event_type="operator.governance.decision",
        ),
        action_fields={"decision": "action"},
        requires_named_approval=True,
        read=Step(
            "read_governance",
            "GET",
            f"{V1}/operator/governance/snapshot",
            authorization=("view", "operator_console"),
        ),
        extra_reads=(
            Step(
                "read_evidence_exports",
                "GET",
                f"{V1}/audit/evidence/exports",
                actor="exporter",
                authorization=("view", "audit"),
            ),
            Step(
                "read_evidence_sources",
                "GET",
                f"{V1}/audit/evidence/sources",
                actor="exporter",
                authorization=("export", "audit"),
            ),
            Step(
                "read_evidence_ledger",
                "GET",
                f"{V1}/audit/evidence/ledger",
                actor="exporter",
                authorization=("export", "audit"),
            ),
            Step(
                "read_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="exporter",
                authorization=("view", "operator_console"),
            ),
            Step(
                "read_foreign_evidence_exports",
                "GET",
                f"{V1}/audit/evidence/exports",
                actor="foreign_exporter",
                authorization=("view", "audit"),
            ),
            Step(
                "read_foreign_evidence_sources",
                "GET",
                f"{V1}/audit/evidence/sources",
                actor="foreign_exporter",
                authorization=("export", "audit"),
            ),
            Step(
                "read_foreign_evidence_ledger",
                "GET",
                f"{V1}/audit/evidence/ledger",
                actor="foreign_exporter",
                authorization=("export", "audit"),
            ),
            Step(
                "read_foreign_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="foreign_exporter",
                authorization=("view", "operator_console"),
            ),
        ),
        writes=(
            _write(
                "decision",
                "POST",
                f"{V1}/operator/governance/decisions",
                body_overrides={"approvalId": "{record.approval_id}", "actorName": "{account.primary}"},
                authorization=("approve", "intervention"),
                required=("approvalId", "decision.id", "decision.decidedAt", "correlation_id"),
                capture={"decision_id": "decision.id"},
                response_bindings={
                    "approvalId": "{record.approval_id}", "action": "{write.decision.action}",
                    "status": "{governance.status}", "finalDecision": "{governance.final_decision}",
                    "decision.approvalId": "{record.approval_id}", "decision.actor": "{account.primary}",
                    "decision.finalDecision": "{governance.final_decision}", "decision.reason": "{governance.reason}",
                    "correlation_id": "{correlation.decision}",
                },
            ),
            _write(
                "export_evidence_package",
                "POST",
                f"{V1}/operator/governance/evidence-package",
                actor="exporter",
                body_overrides={"decisionId": "{record.evidence_decision_id}"},
                expect=frozenset({200}),
                authorization=("export", "audit"),
                audit_event="audit.evidence_export.v1",
                # The reply is bound by GOVERNANCE_EXPORT_POST_CONTRACT, not by dotted paths.
            ),
        ),
        readback=Step("readback_governance", "GET", f"{V1}/operator/governance/snapshot"),
        cross_tenant=Step(
            "foreign_approval_decision",
            "POST",
            f"{V1}/operator/governance/decisions",
            body_from="decision",
            body_overrides={"approvalId": "{foreign.approval_id}"},
            expect=CROSS_TENANT_REFUSALS,
            idempotent=True,
        ),
        record_id_path="approvals[id={record.approval_id}].id",
        record_key="approval_id",
        state_paths=(
            "approvals[id={record.approval_id}].status",
            "approvals[id={record.approval_id}].entityRef",
            "decisions",
            "auditRows",
        ),
        provenance_paths=(
            "approvals[id={record.approval_id}].id",
            "approvals[id={record.approval_id}].status",
        ),
        allowed_values={
            "approvals[id={record.approval_id}].status": (frozenset({"pending"}), "business-data"),
        },
        readback_required=("decisions[id={captured.decision_id}].decidedAt",),
        readback_bindings={
            "approvals[id={record.approval_id}].status": "{governance.status}",
            "decisions[id={captured.decision_id}].approvalId": "{record.approval_id}",
            "decisions[id={captured.decision_id}].finalDecision": "{governance.final_decision}",
            "decisions[id={captured.decision_id}].reason": "{governance.reason}",
            "decisions[id={captured.decision_id}].actor": "{account.primary}",
        },
    ),
    JourneySpec(
        journey_id="franchise",
        title="Franchisee own-store ABAC read and field report",
        selector="/franchisee",
        actor_roles={
            "primary": frozenset({"franchisee"}),
            "denied": frozenset({"operations_manager"}),
        },
        operator_role="",
        required_records=("store_id",),
        required_foreign=("store_id",),
        writes_allowed={"report": frozenset({"report"})},
        read=Step(
            "read_own_store",
            "GET",
            f"{V1}/operator/shell/franchisee?storeId={{record.store_id}}",
            authorization=("view", "franchisee_portal"),
        ),
        writes=(
            _write(
                "report",
                "POST",
                f"{V1}/operator/shell/franchisee/reports",
                body_overrides={"storeId": "{record.store_id}"},
                expect=frozenset({200, 201}),
                required=("report.reportId", "report.createdAt"),
                capture={"report_id": "report.reportId"},
                audit_event="operator.shell.franchisee.report",
                authorization=("create", "franchisee_portal"),
                response_bindings={
                    "report.storeId": "{record.store_id}",
                    "report.subjectId": "{account.primary}",
                    "report.category": "{write.report.category}",
                    "report.message": "{write.report.message}",
                    "report.status": "received",
                    "report.correlationId": "{correlation.report}",
                },
            ),
        ),
        readback=Step(
            "readback_own_store",
            "GET",
            f"{V1}/operator/shell/franchisee?storeId={{record.store_id}}",
        ),
        cross_tenant=Step(
            "foreign_store",
            "GET",
            f"{V1}/operator/shell/franchisee?storeId={{foreign.store_id}}",
        ),
        record_id_path="store.id",
        record_key="store_id",
        record_bindings={
            "meta.scope.storeId": "{record.store_id}",
            "meta.scope.subjectId": "{account.primary}",
        },
        state_paths=("reports", "meta.scope.storeId", "meta.scope.subjectId"),
        provenance_paths=("store.id", "meta.scope.storeId", "meta.scope.subjectId"),
        readback_required=("reports[reportId={captured.report_id}].createdAt",),
        readback_bindings={
            "reports[reportId={captured.report_id}].storeId": "{record.store_id}",
            "reports[reportId={captured.report_id}].subjectId": "{account.primary}",
            "reports[reportId={captured.report_id}].category": "{write.report.category}",
            "reports[reportId={captured.report_id}].message": "{write.report.message}",
            "reports[reportId={captured.report_id}].status": "received",
            "reports[reportId={captured.report_id}].correlationId": "{correlation.report}",
        },
    ),
    JourneySpec(
        journey_id="intake",
        title="Assisted listing intake decision and source-policy rejection",
        selector="/operator?ws=network&tab=intake",
        actor_roles={
            "primary": frozenset({"site_reviewer"}),
            "denied": frozenset({"pricing_manager", "franchisee"}),
        },
        operator_role="expansion-manager",
        required_records=("intake_id",),
        required_foreign=("intake_id",),
        writes_allowed={
            "decide": frozenset({"create", "revise", "duplicate", "quarantine", "reject"})
        },
        reason_rules={
            "decide": (
                frozenset({"create", "revise", "duplicate", "quarantine", "reject"}),
                "reason",
                1,
            )
        },
        domain_audit=DomainAuditSpec(
            write="decide",
            list_path="auditEvents",
            match={
                "actorName": "{account.primary}",
                "targetId": "{record.intake_id}",
                "action": "intake.decide.{write.decide.action}",
                "correlationId": "{correlation.decide}",
            },
            event_type="network_listings.intake.decided",
        ),
        action_fields={"decide": "action"},
        read=Step(
            "read_intake", "GET", f"{V1}/operator/network-listings/intake/{{record.intake_id}}",
            capture={
                "intake_version": "version",
                "intake_source_id": "sourceId",
                "intake_policy": "policy",
                "intake_method": "intakeMethod",
            },
            authorization=("view", "listing"),
        ),
        writes=(
            _write(
                "decide",
                "POST",
                f"{V1}/operator/network-listings/intake/{{record.intake_id}}/decide",
                if_match_capture="intake_version",
                authorization=("update", "listing"),
                required=("id", "tenantId"),
                response_bindings={
                    "id": "{record.intake_id}",
                    "tenantId": "{tenant_id}",
                    "sourceId": "{captured.intake_source_id}",
                    "policy": "{captured.intake_policy}",
                    "intakeMethod": "{captured.intake_method}",
                },
            ),
        ),
        readback=Step(
            "readback_intake",
            "GET",
            f"{V1}/operator/network-listings/intake/{{record.intake_id}}",
        ),
        cross_tenant=Step(
            "foreign_intake",
            "GET",
            f"{V1}/operator/network-listings/intake/{{foreign.intake_id}}",
        ),
        record_id_path="id",
        record_key="intake_id",
        tenant_paths=("tenantId",),
        state_paths=(
            "stage",
            *(f"matchResult.{name}" for name in INTAKE_MATCH_FIELDS),
            "auditEvents",
            "version",
            "sourceId",
            "policy",
            "intakeMethod",
            "snapshotId",
        ),
        readback_bindings={
            "sourceId": "{captured.intake_source_id}",
            "policy": "{captured.intake_policy}",
            "intakeMethod": "{captured.intake_method}",
        },
        provenance_paths=("id", "tenantId", "sourceId", "policy", "intakeMethod", "stage"),
        allowed_values={
            "policy": (frozenset({"APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY"}), "source"),
            "stage": (INTAKE_STAGES, "business-data"),
        },
        policy=PolicySpec(
            submit=Step(
                "policy_blocked_submission",
                "POST",
                f"{V1}/canonical-intakes",
                body_from="policy_probe",
                idempotent=True,
                worker_trigger=True,
                expect=frozenset({201}),
                required=("intake_id", "transition_id", "audit_event_id", "outbox_event_id", "correlation_id"),
                authorization=("create", "listing_collection"),
            ),
            quarantine_stage="QUARANTINED",
            blocked_policies=frozenset({"SOURCE_BLOCKED", "POLICY_UNKNOWN"}),
            readback_path=(f"{V1}/canonical-intakes/{{captured.policy_intake_id}}"
                           "?include_source=true&include_history=true&include_evidence=true"),
        ),
    ),
)

JOURNEY_IDS: tuple[str, ...] = tuple(spec.journey_id for spec in JOURNEYS)
JOURNEYS_BY_ID: Mapping[str, JourneySpec] = {spec.journey_id: spec for spec in JOURNEYS}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_SEGMENT = re.compile(r"^([A-Za-z0-9_]+)(?:\[([A-Za-z0-9_]+)=([^\]]*)\])?$")
_MISSING = object()


def _dig(payload: Any, dotted: str) -> Any:
    current = payload
    for part in dotted.split("."):
        match = _SEGMENT.match(part)
        if match is None or not isinstance(current, dict) or match.group(1) not in current:
            return _MISSING
        current = current[match.group(1)]
        if match.group(2) is not None:
            if not isinstance(current, list):
                return _MISSING
            key, wanted = match.group(2), match.group(3)
            hits = [
                item for item in current if isinstance(item, dict) and str(item.get(key)) == wanted
            ]
            # Two rows claiming one identity are ambiguous evidence, not a pick.
            if len(hits) != 1:
                return _MISSING
            current = hits[0]
    return current


def dig(payload: Any, dotted: str) -> Any:
    """Resolve ``a.b[k=v].c`` (exactly one list match); ``None`` when missing."""

    value = _dig(payload, dotted)
    return None if value is _MISSING else value


def exists(payload: Any, dotted: str) -> bool:
    return _dig(payload, dotted) is not _MISSING


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, list, dict, tuple)):
        return bool(value)
    return True


def _same_json(left: Any, right: Any) -> bool:
    """Equal served JSON. Unlike ``==``, ``1`` and ``1.0`` are not ``true``."""

    return json.dumps(left, sort_keys=True, default=repr) == json.dumps(
        right, sort_keys=True, default=repr
    )


def _object_rows(value: Any) -> bool:
    """A served history: a list, possibly empty, whose every row is an object."""

    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def _idempotency_replayed_header(headers: Mapping[str, Any] | None) -> bool | str | None:
    """Parse ``Idempotency-Replayed`` header when present, or ``None`` if absent."""

    if not isinstance(headers, Mapping):
        return None
    values = [
        value
        for key, value in headers.items()
        if str(key).lower() == "idempotency-replayed"
    ]
    if not values:
        return None
    if len(values) == 1 and isinstance(values[0], str):
        normalized = values[0].strip().lower()
        if normalized == "false":
            return False
        if normalized == "true":
            return True
        return values[0]
    return ", ".join(repr(value) for value in values)


def replayed_write_markers(
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, Any] | None = None,
    require_replay_header: bool = False,
    include_values: bool = True,
) -> list[str]:
    """What a write reply says against having written anything new."""

    markers = [
        f"{name}={payload[name]!r}" if include_values else f"{name}:replayed"
        for name, fresh in FRESH_WRITE_MARKERS.items()
        if name in payload and payload[name] is not fresh
    ]
    nested_export = payload.get("export")
    if isinstance(nested_export, Mapping):
        for name, fresh in FRESH_WRITE_MARKERS.items():
            if name in nested_export and nested_export[name] is not fresh:
                markers.append(
                    f"export.{name}={nested_export[name]!r}"
                    if include_values
                    else f"export.{name}:replayed"
                )
    found_header = False
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == "idempotency-replayed":
                found_header = True
                if not isinstance(value, str) or value.strip().lower() != "false":
                    markers.append(
                        f"header:Idempotency-Replayed={value!r}"
                        if include_values
                        else "header:Idempotency-Replayed:replayed"
                    )
    if require_replay_header and not found_header:
        markers.append("header:Idempotency-Replayed=<missing>")
    return markers


def _blank_to_none(value: Any) -> Any:
    """``""`` and ``null`` are both an absent fact; ``false``, 0 and ``[]`` are none."""

    return None if value == "" else value


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _nonempty_string_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value or not all(_nonempty_str(item) for item in value):
        return None
    return [item.strip() for item in value]


def _binding_matches(path: str, served: Any, wanted: str) -> bool:
    """One served value against its authorized value, by the field's own arity."""

    if path.rsplit(".", 1)[-1] in MULTI_VALUED_BINDING_FIELDS:
        values = _nonempty_string_list(served)
        return values is not None and len(set(values)) == len(values) and wanted in values
    return _nonempty_str(served) and served == wanted


def _contains_simulated_lease_text(value: str) -> bool:
    cleaned = re.sub(r"\bnon[-_\s]+simulated\b", "", value, flags=re.IGNORECASE)
    return "simulated" in cleaned.strip().lower()


def find_netplan_simulated_lease_markers(payload: Any, path: str = "$") -> list[str]:
    """Detect native NetPlan simulated-lease provenance markers anywhere in payload."""

    findings: list[str] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            child_path = f"{path}.{key}"
            if key in {
                "lease_admissibility",
                "leaseDataProvenance",
                "lease_data_provenance",
                "solve_lease_provenance",
            }:
                if value is None:
                    continue
                if not isinstance(value, Mapping):
                    findings.append(f"{child_path}=invalid_type:{type(value).__name__}")
                    continue
                for flag in ("simulated_data_only", "simulatedDataOnly", "is_simulated", "isSimulated"):
                    if flag in value and value[flag] is not False:
                        findings.append(f"{child_path}.{flag}={value[flag]!r}")
                for pkey in ("data_provenance", "dataProvenance"):
                    if pkey in value and value[pkey] is not None:
                        if not isinstance(value[pkey], str):
                            findings.append(
                                f"{child_path}.{pkey}=invalid_type:{type(value[pkey]).__name__}"
                            )
                        elif _contains_simulated_lease_text(value[pkey]):
                            findings.append(f"{child_path}.{pkey}={value[pkey].strip()}")
                for nkey in ("validation_notice", "validationNotice"):
                    if (
                        nkey in value
                        and isinstance(value[nkey], str)
                        and _contains_simulated_lease_text(value[nkey])
                    ):
                        findings.append(f"{child_path}.{nkey}=simulated_notice")
                for skey in ("evidence_snapshot_ids", "evidenceSnapshotIds"):
                    if skey in value and isinstance(value[skey], list):
                        for idx, item in enumerate(value[skey]):
                            if isinstance(item, str) and _contains_simulated_lease_text(item):
                                findings.append(f"{child_path}.{skey}[{idx}]={item.strip()}")
            else:
                findings.extend(find_netplan_simulated_lease_markers(value, child_path))
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            findings.extend(find_netplan_simulated_lease_markers(item, f"{path}[{idx}]"))
    return findings


def _extract_adlift_report_provenance(
    report: Any,
    *,
    expected_campaign_id: Any,
    authorized_campaign: Mapping[str, Any],
    previous_report_version: Any,
    prefix: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(report, dict):
        return None, [f"{prefix}=<not-object>"]
    errors: list[str] = []
    markers = find_surrogate_values(report)
    if markers:
        errors.append(f"{prefix}.surrogatePaths={markers[:5]!r}")
    report_id = report.get("report_id")
    if not _nonempty_str(report_id):
        errors.append(f"{prefix}.report_id={report_id!r} (expected non-empty string)")
    report_version = report.get("report_version")
    if type(report_version) is not int or report_version < 1:
        errors.append(f"{prefix}.report_version={report_version!r} (expected positive int)")
    elif (
        type(previous_report_version) is int
        and previous_report_version >= 1
        and report_version <= previous_report_version
    ):
        errors.append(
            f"{prefix}.report_version={report_version!r} (expected > previous {previous_report_version!r})"
        )
    campaign_id = report.get("campaign_id")
    if not _nonempty_str(campaign_id) or campaign_id != expected_campaign_id:
        errors.append(f"{prefix}.campaign_id={campaign_id!r} (expected {expected_campaign_id!r})")
    model_version = report.get("model_version")
    if not _nonempty_str(model_version) or model_version != ADLIFT_MODEL_VERSION:
        errors.append(
            f"{prefix}.model_version={model_version!r} (expected {ADLIFT_MODEL_VERSION!r})"
        )
    feature_version = report.get("feature_version")
    if not _nonempty_str(feature_version) or feature_version != ADLIFT_FEATURE_VERSION:
        errors.append(
            f"{prefix}.feature_version={feature_version!r} (expected {ADLIFT_FEATURE_VERSION!r})"
        )
    est_meta = report.get("estimator_metadata")
    est_mode: Any = None
    est_lib: Any = None
    est_lib_ver: Any = None
    est_model_ver: Any = None
    if not isinstance(est_meta, dict):
        errors.append(f"{prefix}.estimator_metadata={est_meta!r} (expected object)")
    else:
        est_mode = est_meta.get("execution_mode")
        est_lib = est_meta.get("library")
        est_lib_ver = est_meta.get("library_version")
        est_model_ver = est_meta.get("model_version")
        if est_mode != ADLIFT_PRODUCTION_EXECUTION_MODE:
            errors.append(
                f"{prefix}.estimator_metadata.execution_mode={est_mode!r} "
                f"(expected {ADLIFT_PRODUCTION_EXECUTION_MODE!r})"
            )
        if est_lib != ADLIFT_PRODUCTION_LIBRARY:
            errors.append(
                f"{prefix}.estimator_metadata.library={est_lib!r} "
                f"(expected {ADLIFT_PRODUCTION_LIBRARY!r})"
            )
        if not _nonempty_str(est_lib_ver):
            errors.append(
                f"{prefix}.estimator_metadata.library_version={est_lib_ver!r} "
                "(expected non-empty string)"
            )
        if not _nonempty_str(est_model_ver) or est_model_ver != ADLIFT_MODEL_VERSION or (
            _nonempty_str(model_version) and est_model_ver != model_version
        ):
            errors.append(
                f"{prefix}.estimator_metadata.model_version={est_model_ver!r} "
                f"(expected {ADLIFT_MODEL_VERSION!r})"
            )
    generated_at = report.get("generated_at")
    if not _nonempty_str(generated_at):
        errors.append(f"{prefix}.generated_at={generated_at!r} (expected non-empty string)")
    expected_snapshots = _nonempty_string_list(authorized_campaign.get("source_snapshot_ids"))
    report_snapshots = _nonempty_string_list(report.get("source_snapshot_ids"))
    if report_snapshots is None:
        errors.append(
            f"{prefix}.source_snapshot_ids={report.get('source_snapshot_ids')!r} (expected non-empty string list)"
        )
    elif expected_snapshots is None or sorted(set(report_snapshots)) != sorted(
        set(expected_snapshots)
    ):
        errors.append(
            f"{prefix}.source_snapshot_ids={report_snapshots!r} (expected {expected_snapshots!r})"
        )
    expected_treatment = _nonempty_string_list(authorized_campaign.get("treatment_store_ids"))
    report_treatment = _nonempty_string_list(report.get("treatment_store_ids"))
    if report_treatment is None:
        errors.append(
            f"{prefix}.treatment_store_ids={report.get('treatment_store_ids')!r} (expected non-empty string list)"
        )
    elif expected_treatment is None or report_treatment != expected_treatment:
        errors.append(
            f"{prefix}.treatment_store_ids={report_treatment!r} (expected {expected_treatment!r})"
        )
    expected_controls = _nonempty_string_list(authorized_campaign.get("candidate_control_store_ids"))
    report_controls = _nonempty_string_list(report.get("control_store_ids"))
    if report_controls is None:
        errors.append(
            f"{prefix}.control_store_ids={report.get('control_store_ids')!r} (expected non-empty string list)"
        )
    elif expected_controls is None or not (set(report_controls) <= set(expected_controls)):
        errors.append(
            f"{prefix}.control_store_ids={report_controls!r} (expected non-empty subset of {expected_controls!r})"
        )
    raw_matches = report.get("matched_controls")
    matched_controls_summary: list[dict[str, str]] | None = None
    if not isinstance(raw_matches, list) or not raw_matches:
        errors.append(
            f"{prefix}.matched_controls={raw_matches!r} (expected non-empty list)"
        )
    else:
        parsed_matches: list[dict[str, str]] = []
        match_ok = True
        for idx, item in enumerate(raw_matches):
            if (
                not isinstance(item, dict)
                or not _nonempty_str(item.get("treatment_store_id"))
                or not _nonempty_str(item.get("control_store_id"))
            ):
                errors.append(f"{prefix}.matched_controls[{idx}]={item!r} (invalid entry)")
                match_ok = False
                continue
            t_store = item["treatment_store_id"].strip()
            c_store = item["control_store_id"].strip()
            if report_treatment is not None and t_store not in set(report_treatment):
                errors.append(
                    f"{prefix}.matched_controls[{idx}].treatment_store_id={t_store!r} "
                    f"(not in treatment_store_ids {report_treatment!r})"
                )
                match_ok = False
            if expected_treatment is not None and t_store not in set(expected_treatment):
                errors.append(
                    f"{prefix}.matched_controls[{idx}].treatment_store_id={t_store!r} "
                    f"(not in authorized treatment {expected_treatment!r})"
                )
                match_ok = False
            if expected_controls is not None and c_store not in set(expected_controls):
                errors.append(
                    f"{prefix}.matched_controls[{idx}].control_store_id={c_store!r} "
                    f"(not in authorized candidate controls {expected_controls!r})"
                )
                match_ok = False
            parsed_matches.append({"treatment_store_id": t_store, "control_store_id": c_store})
        if match_ok:
            match_controls_list = [item["control_store_id"] for item in parsed_matches]
            if report_controls is not None and match_controls_list != report_controls:
                errors.append(
                    f"{prefix}.matched_controls controls={match_controls_list!r} "
                    f"(expected {report_controls!r})"
                )
            else:
                matched_controls_summary = parsed_matches
    card = report.get("report_card")
    card_treatment: list[str] | None = None
    card_controls: list[str] | None = None
    if not isinstance(card, dict):
        errors.append(f"{prefix}.report_card={card!r} (expected object)")
    else:
        card_treatment = _nonempty_string_list(card.get("treatmentStores"))
        card_controls = _nonempty_string_list(card.get("controlStores"))
        if card_treatment is None:
            errors.append(
                f"{prefix}.report_card.treatmentStores={card.get('treatmentStores')!r} "
                "(expected non-empty string list)"
            )
        elif report_treatment is not None and card_treatment != report_treatment:
            errors.append(
                f"{prefix}.report_card.treatmentStores={card_treatment!r} "
                f"(expected {report_treatment!r})"
            )
        if card_controls is None:
            errors.append(
                f"{prefix}.report_card.controlStores={card.get('controlStores')!r} "
                "(expected non-empty string list)"
            )
        elif report_controls is not None and card_controls != report_controls:
            errors.append(
                f"{prefix}.report_card.controlStores={card_controls!r} "
                f"(expected {report_controls!r})"
            )
    provenance = {
        "report_id": report_id,
        "report_version": report_version,
        "report_sha256": outcome_content_digest(report) if not markers else None,
        "campaign_id": campaign_id,
        "model_version": model_version,
        "feature_version": feature_version,
        "estimator_execution_mode": est_mode,
        "estimator_library": est_lib,
        "estimator_library_version": est_lib_ver,
        "estimator_model_version": est_model_ver,
        "source_snapshot_ids": report_snapshots,
        "treatment_store_ids": report_treatment,
        "control_store_ids": report_controls,
        "matched_controls": matched_controls_summary,
        "report_card_treatment_stores": card_treatment,
        "report_card_control_stores": card_controls,
        "generated_at": generated_at,
    }
    return provenance, errors


def _parse_aware_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        return parsed.astimezone(UTC)
    except OverflowError:
        # An aware time whose UTC instant leaves datetime's range has no
        # comparable value; callers refuse it like any other unusable time.
        return None


def _netplan_solve_timestamp_fresh(
    solved_at: Any,
    *,
    before_solved_at: Any = None,
    previous_completed_at: Any = None,
) -> bool:
    new_dt = _parse_aware_datetime(solved_at)
    if new_dt is None:
        return False
    if before_solved_at is not None:
        before_dt = _parse_aware_datetime(before_solved_at)
        if before_dt is None or new_dt <= before_dt:
            return False
    if previous_completed_at is not None:
        prev_dt = _parse_aware_datetime(previous_completed_at)
        if prev_dt is None or new_dt <= prev_dt:
            return False
    return True


def _netplan_prior_solve_time_problems(
    *, before_solved_at: Any, previous_completed_at: Any
) -> list[str]:
    """Earlier solve times, when served, must convert to UTC to prove freshness."""

    return [
        f"{name}={value!r} (expected a timezone-aware time representable in UTC)"
        for name, value in (
            ("solve.solved_at", before_solved_at),
            ("netPlanJob.completedAt", previous_completed_at),
        )
        if value is not None and _parse_aware_datetime(value) is None
    ]


def netplan_approval_record_valid(
    record: Any,
    *,
    scenario_id: Any,
    approver: Any,
    approval_ref: Any,
    expected_reason_digest: Any,
    modelled_classes: Any,
    unmodelled_classes: Any,
    disclosure: Mapping[str, Any],
) -> bool:
    """One served ``ApprovalRecord`` against the named approval and this solve."""

    if not isinstance(record, dict):
        return False
    return (
        _nonempty_str(record.get("approval_id"))
        and _nonempty_str(scenario_id)
        and record.get("scenario_id") == scenario_id
        and _canonical_uuid(approver) is not None
        and record.get("actor_id") == record.get("approval_principal_id") == approver
        and _nonempty_str(approval_ref)
        and record.get("approval_receipt_id") == approval_ref
        and record.get("decision") == "approved"
        and record.get("authentic_approval_verified") is True
        and _parse_aware_datetime(record.get("decided_at")) is not None
        and _nonempty_str(record.get("reason"))
        and outcome_content_digest({"reason": record["reason"]}) == expected_reason_digest
        and _nonempty_string_list(modelled_classes) is not None
        and record.get("modelled_constraint_classes") == modelled_classes
        and _nonempty_string_list(unmodelled_classes) is not None
        and record.get("unmodelled_constraint_classes") == unmodelled_classes
        and _nonempty_str(record.get("solver_problem_hash"))
        and record.get("solver_problem_hash") == disclosure.get("solver_problem_hash")
        and record.get("selected_candidate_id")
        == disclosure.get("selected_candidate_id")
        == scenario_id
        and _nonempty_str(record.get("disclosure_policy_version_id"))
        and record.get("disclosure_policy_version_id") == disclosure.get("policy_version_id")
        and (
            not disclosure.get("requires_acknowledgement")
            or (
                _nonempty_str(record.get("disclosure_acknowledgement_id"))
                and record.get("disclosure_acknowledgement_id")
                == disclosure.get("acknowledgement_id")
            )
        )
    )


def _netplan_approval_ids(rows: Any) -> list[str] | None:
    """Validate a served NetPlan ``approvals`` list and return its unique IDs."""

    if not _object_rows(rows):
        return None
    ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        approval_id = row.get("approval_id")
        if not _nonempty_str(approval_id) or approval_id in seen:
            return None
        seen.add(approval_id)
        ids.append(approval_id)
    return ids


def netplan_approvals_history_valid(
    *,
    before_rows: Any,
    solved_rows: Any,
    submitted_rows: Any,
    after_rows: Any,
    approval_id: Any,
) -> bool:
    """Require prior approvals to stay identical through solve/submit until decide."""

    if not _nonempty_str(approval_id):
        return False
    before_ids = _netplan_approval_ids(before_rows)
    solved_ids = _netplan_approval_ids(solved_rows)
    submitted_ids = _netplan_approval_ids(submitted_rows)
    after_ids = _netplan_approval_ids(after_rows)
    if None in (before_ids, solved_ids, submitted_ids, after_ids):
        return False
    assert (
        before_ids is not None
        and solved_ids is not None
        and submitted_ids is not None
        and after_ids is not None
    )
    return (
        before_ids == solved_ids == submitted_ids
        and approval_id not in before_ids
        and after_ids == [*before_ids, approval_id]
    )


def _netplan_submit_reason(writes: Mapping[str, Mapping[str, Any]]) -> str:
    raw = _as_dict(_as_dict(writes.get("submit")).get("body")).get("reason")
    return raw.strip() if isinstance(raw, str) and raw.strip() else NETPLAN_SUBMIT_DEFAULT_REASON


def _netplan_transition_matches(
    row: Any,
    *,
    from_status: str,
    to_status: str,
    actor: Any,
    correlation_id: Any,
    reason: str | None = None,
    reason_digest: Any = None,
    occurred_at: Any = None,
) -> bool:
    """Validate one ``StatusTransition.to_dict()`` entry against exact actor/reason/time/correlation."""

    if not isinstance(row, dict):
        return False
    if row.get("from_status") != from_status or row.get("to_status") != to_status:
        return False
    if _canonical_uuid(actor) is None or row.get("actor") != actor:
        return False
    if not _nonempty_str(correlation_id) or row.get("correlation_id") != correlation_id:
        return False
    row_reason = row.get("reason")
    if not _nonempty_str(row_reason):
        return False
    if reason is not None and row_reason != reason:
        return False
    if reason_digest is not None and (
        not isinstance(reason_digest, str)
        or not bool(DIGEST_PATTERN.fullmatch(reason_digest))
        or outcome_content_digest({"reason": row_reason}) != reason_digest
    ):
        return False
    row_time = _parse_aware_datetime(row.get("occurred_at"))
    if row_time is None:
        return False
    if occurred_at is not None:
        expected_time = _parse_aware_datetime(occurred_at)
        if expected_time is None or row_time != expected_time:
            return False
    return True


def netplan_status_history_valid(
    *,
    stage: str,
    before_history: Any,
    solved_history: Any,
    submitted_history: Any = None,
    after_history: Any = None,
    scenario_correlation_id: Any,
    primary_actor: Any,
    solve_reason_digest: Any,
    solve_completed_at: Any,
    submit_reason_digest: Any = None,
    approval: Mapping[str, Any] | None = None,
    approver_actor: Any = None,
) -> bool:
    """Shared NetPlan status_history validator across runner stages and gate verification."""

    if stage not in {"solved", "submitted", "approved"}:
        return False
    if not _object_rows(before_history) or not _object_rows(solved_history):
        return False
    if len(solved_history) != len(before_history) + 1:
        return False
    if not _same_json(solved_history[:-1], before_history):
        return False
    if not _netplan_transition_matches(
        solved_history[-1],
        from_status="draft",
        to_status="solved",
        actor=primary_actor,
        correlation_id=scenario_correlation_id,
        reason_digest=solve_reason_digest,
        occurred_at=solve_completed_at,
    ):
        return False
    if stage == "solved":
        return True
    if not _object_rows(submitted_history):
        return False
    if len(submitted_history) != len(solved_history) + 1:
        return False
    if not _same_json(submitted_history[:-1], solved_history):
        return False
    if not _netplan_transition_matches(
        submitted_history[-1],
        from_status="solved",
        to_status="pending_approval",
        actor=primary_actor,
        correlation_id=scenario_correlation_id,
        reason_digest=submit_reason_digest,
    ):
        return False
    if stage == "submitted":
        return True
    if not isinstance(approval, Mapping) or not _object_rows(after_history):
        return False
    if len(after_history) != len(submitted_history) + 1:
        return False
    if not _same_json(after_history[:-1], submitted_history):
        return False
    actor_id = approval.get("actor_id")
    approval_reason = approval.get("reason")
    decided_at = approval.get("decided_at")
    if _canonical_uuid(actor_id) is None or actor_id == primary_actor:
        return False
    if approver_actor is not None and actor_id != approver_actor:
        return False
    if not _nonempty_str(approval_reason) or _parse_aware_datetime(decided_at) is None:
        return False
    return _netplan_transition_matches(
        after_history[-1],
        from_status="pending_approval",
        to_status="approved",
        actor=actor_id,
        correlation_id=scenario_correlation_id,
        reason=approval_reason,
        occurred_at=decided_at,
    )


def _netplan_options_by_entity_valid(options_by_entity: Any, store_id: Any) -> bool:
    return (
        isinstance(options_by_entity, dict)
        and _nonempty_str(store_id)
        and store_id in options_by_entity
        and isinstance(options_by_entity[store_id], list)
        and bool(options_by_entity[store_id])
    )


def _parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _store_ops_review_record_hash(record: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(dict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _operations_transition_reason(
    action: Any, body: Mapping[str, Any], *, allow_envelope: bool = True
) -> str | None:
    if not isinstance(action, str) or action not in STORE_OPS_SUBMISSION_ALLOWED_FIELDS:
        return None
    if not isinstance(body, Mapping):
        return None
    if allow_envelope and body.get("payload") not in (None, {}):
        return None
    allowed = set(STORE_OPS_SUBMISSION_ALLOWED_FIELDS[action])
    if allow_envelope:
        allowed |= set(STORE_OPS_ENVELOPE_FIELDS) | {"payload"}
    if set(body) - allowed:
        return None
    for key in STORE_OPS_REASON_FIELDS[action]:
        value = body.get(key)
        if _nonempty_str(value):
            return value.strip()
    return None


def _store_ops_review_record_valid(
    history_key: str,
    record: Any,
    *,
    issue_id: Any,
    store_id: Any,
) -> bool:
    """Validate one Store Ops review record against ``store_ops_reviews.record_contract``."""

    if not isinstance(record, dict) or not _nonempty_str(issue_id) or not _nonempty_str(store_id):
        return False
    if history_key == "outcomeReviews":
        expected_keys = STORE_OPS_REVIEW_BASE_FIELDS
        allowed_sub = STORE_OPS_SUBMISSION_ALLOWED_FIELDS["outcome"]
    elif history_key == "replyReviews":
        expected_keys = STORE_OPS_REVIEW_BASE_FIELDS | {"deliveryStatus"}
        if record.get("deliveryStatus") != "not_sent":
            return False
        allowed_sub = STORE_OPS_REPLY_REVIEW_SUBMISSION_FIELDS
    elif history_key == "workflowRecords":
        action = record.get("action")
        if not isinstance(action, str) or action not in STORE_OPS_WORKFLOW_FIXED_FIELDS:
            return False
        fixed = STORE_OPS_WORKFLOW_FIXED_FIELDS[action]
        for key, expected in fixed.items():
            if isinstance(expected, bool):
                if record.get(key) is not expected:
                    return False
            elif record.get(key) != expected:
                return False
        expected_keys = STORE_OPS_REVIEW_BASE_FIELDS | {"action"} | set(fixed)
        allowed_sub = (
            STORE_OPS_CAMERA_PURPOSE_SUBMISSION_FIELDS
            if action == "camera-purpose"
            else STORE_OPS_SUBMISSION_ALLOWED_FIELDS[action]
        )
    else:
        return False

    if set(record) != expected_keys:
        return False
    rec_id = record.get("id")
    if (
        not _nonempty_str(rec_id)
        or rec_id != record.get("workflowAuditId")
        or record.get("issueId") != issue_id
        or record.get("storeId") != store_id
        or not isinstance(record.get("actorName"), str)
        or not isinstance(record.get("actorRoleId"), str)
        or not _nonempty_str(record.get("correlationId"))
        or not _nonempty_str(record.get("auditEventId"))
        or _parse_aware_datetime(record.get("recordedAt")) is None
        or _parse_aware_datetime(record.get("sourceIssueUpdatedAt")) is None
    ):
        return False
    actor_evidence = record.get("actorEvidence")
    actor_subject_id = record.get("actorSubjectId")
    if actor_evidence == "authenticated_principal":
        if not _nonempty_str(actor_subject_id):
            return False
    elif actor_evidence == "caller_supplied":
        if actor_subject_id is not None:
            return False
    else:
        return False
    evidence_ids = record.get("evidenceIds")
    if not isinstance(evidence_ids, list) or not all(isinstance(item, str) for item in evidence_ids):
        return False
    submission = record.get("submission")
    if not isinstance(submission, dict) or set(submission) - allowed_sub:
        return False
    if history_key == "outcomeReviews":
        outcome = submission.get("outcome")
        if (
            outcome not in {"effective", "ineffective", "inconclusive"}
            or not _nonempty_str(submission.get("impactSummary"))
            or not isinstance(submission.get("evidenceSummary"), str)
            or not isinstance(submission.get("closeIssue"), bool)
        ):
            return False
        if outcome != "effective" and (
            submission.get("closeIssue") is not False
            or submission.get("followUpTarget") not in {"storeOps", "growth", "network", "govern"}
            or not _nonempty_str(submission.get("followUpAction"))
        ):
            return False
    elif history_key == "replyReviews":
        decision = submission.get("decision")
        if (
            submission.get("channel") not in {"google", "customerService"}
            or decision not in {"approve", "return", "reject"}
            or not _nonempty_str(submission.get("draftReply"))
            or not isinstance(submission.get("publishAfterApproval"), bool)
        ):
            return False
        if decision != "approve" and (
            not _nonempty_str(submission.get("reviewerNote"))
            or submission.get("publishAfterApproval") is not False
        ):
            return False
    elif history_key == "workflowRecords" and record.get("action") == "camera-purpose":
        retention = submission.get("retentionHours")
        if not _nonempty_str(submission.get("purpose")) or (
            retention is not None and (type(retention) is not int or not 1 <= retention <= 72)
        ):
            return False
    return True


def _store_ops_review_history_valid(
    history_key: str,
    rows: Any,
    *,
    issue_id: Any,
    store_id: Any,
) -> bool:
    """Validate one Store Ops review history list against contract and issue/store scope."""

    if rows is None:
        return True
    if not _object_rows(rows):
        return False
    seen_ids: set[str] = set()
    for row in rows:
        if not _store_ops_review_record_valid(
            history_key, row, issue_id=issue_id, store_id=store_id
        ):
            return False
        row_id = row["id"]
        if row_id in seen_ids:
            return False
        seen_ids.add(row_id)
    return True


def _operations_workflow_record_valid(
    *,
    action: Any,
    before_rows: Any,
    after_rows: Any,
    written_rows: Any = _MISSING,
    before_other: Any = None,
    after_other: Any = None,
    written_other: Any = _MISSING,
    before_replies: Any = None,
    after_replies: Any = None,
    written_replies: Any = _MISSING,
    workflow_audit_id: Any,
    expected_audit_event_id: Any = None,
    issue_id: Any,
    store_id: Any,
    expected_actor: Any,
    expected_correlation_id: Any,
    expected_reason: Any,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    def _unchanged_history(
        history_key: str, before_val: Any, after_val: Any, written_val: Any
    ) -> bool:
        if not _store_ops_review_history_valid(
            history_key, before_val, issue_id=issue_id, store_id=store_id
        ) or not _store_ops_review_history_valid(
            history_key, after_val, issue_id=issue_id, store_id=store_id
        ):
            return False
        if before_val is None:
            if after_val not in (None, []):
                return False
            if written_val is not _MISSING and (
                written_val not in (None, []) or not _same_json(written_val, after_val)
            ):
                return False
            return True
        if not _object_rows(before_val) or not _same_json(after_val, before_val):
            return False
        if written_val is not _MISSING and not _same_json(written_val, before_val):
            return False
        return True

    if not isinstance(action, str) or action not in STORE_OPS_SUBMISSION_ALLOWED_FIELDS:
        return False, None, None
    active_history_key = "outcomeReviews" if action == "outcome" else "workflowRecords"
    other_history_key = "workflowRecords" if action == "outcome" else "outcomeReviews"
    if not _store_ops_review_history_valid(
        active_history_key, before_rows, issue_id=issue_id, store_id=store_id
    ) or not _store_ops_review_history_valid(
        active_history_key, after_rows, issue_id=issue_id, store_id=store_id
    ):
        return False, None, None
    if before_rows is None:
        prior: list[Any] = []
    elif _object_rows(before_rows):
        prior = before_rows
    else:
        return False, None, None
    if not _object_rows(after_rows) or len(after_rows) != len(prior) + 1:
        return False, None, None
    if not _same_json(after_rows[:-1], prior):
        return False, None, None
    if written_rows is not _MISSING and not _same_json(written_rows, after_rows):
        return False, None, None
    if not _unchanged_history(other_history_key, before_other, after_other, written_other):
        return False, None, None
    if not _unchanged_history("replyReviews", before_replies, after_replies, written_replies):
        return False, None, None
    rec = after_rows[-1]
    if not isinstance(rec, dict):
        return False, None, None
    prior_ids = {item.get("id") for item in prior if isinstance(item, dict) and _nonempty_str(item.get("id"))}
    rec_id = rec.get("id")
    if (
        not _nonempty_str(rec_id)
        or rec_id in prior_ids
        or not _nonempty_str(workflow_audit_id)
        or rec_id != workflow_audit_id
        or rec.get("workflowAuditId") != workflow_audit_id
    ):
        return False, None, None
    if action != "outcome" and rec.get("action") != action:
        return False, None, None
    if not _nonempty_str(issue_id) or rec.get("issueId") != issue_id:
        return False, None, None
    if not _nonempty_str(store_id) or rec.get("storeId") != store_id:
        return False, None, None
    expected_actor_id = _canonical_uuid(expected_actor)
    if (
        expected_actor_id is None
        or _canonical_uuid(rec.get("actorSubjectId")) != expected_actor_id
        or rec.get("actorEvidence") != "authenticated_principal"
    ):
        return False, None, None
    if not _nonempty_str(expected_correlation_id) or rec.get("correlationId") != expected_correlation_id:
        return False, None, None
    audit_event_id = rec.get("auditEventId")
    if not _nonempty_str(audit_event_id):
        return False, None, None
    if expected_audit_event_id is not None and (
        not _nonempty_str(expected_audit_event_id) or audit_event_id != expected_audit_event_id
    ):
        return False, None, None
    if not _nonempty_str(rec.get("recordedAt")):
        return False, None, None
    submission = rec.get("submission")
    if (
        not isinstance(submission, dict)
        or not _nonempty_str(expected_reason)
        or _operations_transition_reason(action, submission, allow_envelope=False) != expected_reason
    ):
        return False, None, None
    return True, rec, _store_ops_review_record_hash(rec)


def _franchise_reports_in_scope(
    rows: Any, *, store_id: Any, subject_id: Any
) -> bool:
    if not isinstance(rows, list) or not _nonempty_str(store_id) or _canonical_uuid(subject_id) is None:
        return False
    expected_subject = _canonical_uuid(subject_id)
    for row in rows:
        if not isinstance(row, dict):
            return False
        if row.get("storeId") != store_id or _canonical_uuid(row.get("subjectId")) != expected_subject:
            return False
    return True


def _franchise_report_reason_digest(
    metadata: Mapping[str, Any],
    rows: Any,
    *,
    report_id: Any,
    store_id: Any,
    subject_id: Any,
    correlation_id: Any,
    outcomes: Mapping[str, Any],
) -> str:
    """The event's ``reasonDigest``, or ``""`` unless the own-store report proves it.

    Every store in a tenant can list its platform events, so the event carries a
    digest and never the text. The text is read from the one durable report the
    event names, and must be the report the scope authorized.
    """

    matched = (
        [row for row in rows if row.get("reportId") == report_id]
        if _nonempty_str(report_id) and _object_rows(rows)
        else []
    )
    if len(matched) != 1 or not _franchise_reports_in_scope(
        matched, store_id=store_id, subject_id=subject_id
    ):
        return ""
    row, digest = matched[0], metadata.get("reasonDigest")
    if (
        not _nonempty_str(row.get("message"))
        or not _nonempty_str(correlation_id)
        or row.get("correlationId") != correlation_id
        or any(metadata.get(key) != row.get(key) for key in ("reportId", "storeId", "category"))
        or outcome_content_digest({key: row.get(key) for key in ("category", "message")})
        != outcomes.get("report_content_digest")
        or not isinstance(digest, str)
        or digest != outcome_content_digest({"reason": row["message"]})
        or digest != outcomes.get("report_reason_digest")
    ):
        return ""
    return digest


#: Fields only the issue itself carries; a refusal that has one has served content.
STORE_OPS_ISSUE_CONTENT_KEYS = frozenset({
    "issue", "tenantId", "storeId", "severity", "ownerRoleId", "ownerName", "slaDueAt",
    "relatedGrowthId", "workflowRecords", "outcomeReviews", "replyReviews",
})


def store_ops_issue_content_paths(
    value: Any, issue: Mapping[str, Any], path: str = "$"
) -> list[str]:
    """Where ``value`` serves content of ``issue``. Its id is the caller's own input."""

    if isinstance(value, dict):
        return [
            found
            for key, child in value.items()
            for found in (
                [f"{path}.{key}"] if key in STORE_OPS_ISSUE_CONTENT_KEYS
                else store_ops_issue_content_paths(child, issue, f"{path}.{key}")
            )
        ]
    if isinstance(value, list):
        return [
            found
            for index, child in enumerate(value)
            for found in store_ops_issue_content_paths(child, issue, f"{path}[{index}]")
        ]
    held = [issue.get(key) for key in ("tenantId", "storeId", "title")]
    return (
        [path]
        if isinstance(value, str) and any(_nonempty_str(item) and item in value for item in held)
        else []
    )


def foreign_issue_view(response: Response, correlation_id: str) -> dict[str, Any]:
    """What the owning tenant was served for the foreign issue, as receipt evidence."""

    issue = _as_dict(response.payload.get("issue")) if not response.failed else {}
    return {
        "correlation_id": correlation_id,
        "status": response.status,
        "record_id": issue.get("id"),
        "tenant_id": issue.get("tenantId"),
        "store_id": issue.get("storeId"),
    }


def foreign_issue_view_problems(
    view: Any, *, foreign: Mapping[str, str], foreign_tenant_id: str | None
) -> list[str]:
    """Why ``view`` is not the owning tenant's own read of the authorized foreign issue."""

    view = _as_dict(view)
    problems: list[str] = []
    if type(view.get("status")) is not int or view["status"] != 200:
        problems.append(f"status={view.get('status')!r}")
    if not _nonempty_str(view.get("correlation_id")):
        problems.append("correlation_id missing")
    if not _nonempty_str(foreign.get("issue_id")) or view.get("record_id") != foreign["issue_id"]:
        problems.append(f"issue.id={view.get('record_id')!r} (expected {foreign.get('issue_id')!r})")
    if foreign_tenant_id is None or _canonical_uuid(view.get("tenant_id")) != foreign_tenant_id:
        problems.append(f"issue.tenantId={view.get('tenant_id')!r} (expected {foreign_tenant_id!r})")
    if not _nonempty_str(view.get("store_id")) or (
        "store_id" in foreign and view["store_id"] != foreign["store_id"]
    ):
        problems.append(
            f"issue.storeId={view.get('store_id')!r} (expected {foreign.get('store_id', 'any')!r})"
        )
    return problems


def cross_tenant_issue_refusal_problems(refusal: Any) -> list[str]:
    """Why ``refusal`` is not a content-free refusal of the foreign issue."""

    refusal = _as_dict(refusal)
    problems: list[str] = []
    status = refusal.get("status")
    if type(status) is not int or status not in CROSS_TENANT_ISSUE_REFUSALS:
        problems.append(f"status={status!r} (expected 403/404)")
    # The client drops a body that is no JSON object, so what it held is unknown. The API
    # always explains its refusal; a bare 404 may not even be the API's.
    if refusal.get("body_read") is not True:
        problems.append("refusal body missing or unreadable")
    if refusal.get("content_paths") != []:
        problems.append(f"record content served at {refusal.get('content_paths')!r}")
    if not _nonempty_str(refusal.get("correlation_id")):
        problems.append("correlation_id missing")
    return problems


def cross_tenant_issue_owner_problems(
    proof: Any, *, foreign: Mapping[str, str], foreign_tenant_id: str | None
) -> list[str]:
    """Why ``proof`` does not show the refused issue existing before and after the refusal."""

    proof = _as_dict(proof)
    before, after = _as_dict(proof.get("owner_read")), _as_dict(proof.get("owner_reread"))
    problems = [
        f"{name}: {problem}"
        for name, view in (("owner_read", before), ("owner_reread", after))
        for problem in foreign_issue_view_problems(
            view, foreign=foreign, foreign_tenant_id=foreign_tenant_id
        )
    ]
    if before.get("store_id") != after.get("store_id"):
        problems.append("the two owner reads name different stores")
    return problems


def grant_step(spec: JourneySpec, slot: str) -> Step:
    """The read whose allow decision proves ``slot``'s grant: its first one."""

    return next(
        (step for step in (spec.read, *spec.extra_reads) if step.actor == slot), spec.read
    )


def expected_authorization(step: Step, write_action: Any = None) -> tuple[str, str]:
    """The (RBAC action, resource type) the route guard of ``step`` records."""

    action, resource = step.authorization
    if step.authorization_actions:
        action = step.authorization_actions.get(str(write_action), "")
    return action, resource


def decision_authorizes(action: Any, resource: Any, expected: tuple[str, str]) -> bool:
    """A served decision grants only the action and resource it names.

    The guard records the bare resource type. Object-level decisions of the
    same request (``netplan/<store>``) are further rows, never a substitute.
    """

    return all(expected) and (action, resource) == expected


def allowed_value_served(value: Any, allowed: Collection[str]) -> bool:
    return isinstance(value, str) and value in allowed


def operations_transition_admissible(
    state: Mapping[str, Any],
    action: Any,
    body: Mapping[str, Any],
    *,
    issue_id: Any = None,
    store_id: Any = None,
) -> bool:
    """Whether the issue, as served before the write, admits this transition."""

    core = {key: state.get(key) for key in OPERATIONS_CORE_KEYS}
    admitted = {
        "triage": {"new", "waitingevidence"},
        "assign": {"triaged"},
        "actions": {"assigned"},
        "field-report": {"inprogress", "executed"},
        "outcome": {"observing", "outcomeready"},
    }
    status = state.get("issue.status")
    resolved_store = store_id if store_id is not None else state.get("issue.storeId")
    return (
        isinstance(status, str)
        and (status in admitted[action] if action in admitted else status != "closed")
        and all(
            # An issue without any history yet may leave it out; any served row
            # must obey store_ops_reviews.record_contract and match this issue/store.
            _store_ops_review_history_valid(
                key, state.get(f"issue.{key}"), issue_id=issue_id, store_id=resolved_store
            )
            for key in ("workflowRecords", "outcomeReviews", "replyReviews")
        )
        and operations_expected_state(core, str(action), body) != core
    )


def netplan_draft_admissible(state: Mapping[str, Any], store_id: Any) -> bool:
    """Only a draft holding this store's options may be solved and submitted.

    Its approvals and status_history must be readable: the new ones are told apart from them.
    """

    return (
        state.get("status") == "draft"
        and _nonempty_str(state.get("correlation_id"))
        and _netplan_options_by_entity_valid(state.get("options_by_entity"), store_id)
        and _netplan_approval_ids(state.get("approvals")) is not None
        and _object_rows(state.get("status_history"))
    )


def _priceops_items_valid(items: Any) -> bool:
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if not isinstance(item, dict):
            return False
        if not _nonempty_str(item.get("item_id")) or not _nonempty_str(item.get("store_id")):
            return False
        if _nonempty_string_list(item.get("source_snapshot_ids")) is None:
            return False
    return True


def _event_outcome(event: Mapping[str, Any]) -> str:
    has_outcome = "outcome" in event and event.get("outcome") is not None
    has_result = "result" in event and event.get("result") is not None
    if has_outcome and not isinstance(event.get("outcome"), str):
        return ""
    if has_result and not isinstance(event.get("result"), str):
        return ""
    out = event["outcome"].strip().lower() if has_outcome else ""
    res = event["result"].strip().lower() if has_result else ""
    if has_outcome and has_result and out != res:
        return ""
    return out or res


def outcome_content_digest(fields: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(dict(fields), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def netplan_disclosure_ready(
    payload: Mapping[str, Any],
    records: Mapping[str, Any],
    tenant_id: Any,
    *,
    require_selected_candidate: bool = False,
) -> bool:
    proof = _as_dict(payload.get("approval_disclosure_readiness"))
    selected = payload.get("selected_candidate_id")
    scenario_model_version = payload.get("model_version")
    solve_scenario_id = dig(payload, "solve.scenario_id")
    solve_model_version = dig(payload, "solve.model_version")
    selected_ok = (
        selected == proof.get("selected_candidate_id")
        if require_selected_candidate
        else (selected is None or selected == proof.get("selected_candidate_id"))
    )
    return (
        proof.get("ready") is True and proof.get("tenant_id") == tenant_id
        and proof.get("scenario_id") == records.get("scenario_id")
        and proof.get("selected_candidate_id") == records.get("scenario_id")
        and selected_ok
        and dig(payload, "solve.is_stale") is False
        and solve_scenario_id == records.get("scenario_id")
        and _nonempty_str(scenario_model_version)
        and _nonempty_str(solve_model_version)
        and solve_model_version == scenario_model_version
        and _present(proof.get("solver_problem_hash"))
        and proof.get("solver_problem_hash") == dig(payload, "solve.problem_hash")
        and _present(proof.get("policy_version_id")) and _present(proof.get("checked_at"))
        and type(proof.get("requires_acknowledgement")) is bool
        and not find_netplan_simulated_lease_markers(payload)
        and (not proof["requires_acknowledgement"] or _present(proof.get("acknowledgement_id")))
    )


def _normalized_netplan_solver_status(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in NETPLAN_FEASIBLE_SOLVER_STATUSES else None


def _netplan_solve_result_and_engine_ok(
    solve_obj: Mapping[str, Any],
    *,
    expected_solver_status: Any,
    expected_solver_version: Any,
    expected_model_version: Any,
    expected_feature_version: Any,
    expected_modelled_classes: Any,
    expected_unmodelled_classes: Any,
    expected_execution_mode: Any = NETPLAN_PRODUCTION_EXECUTION_MODE,
    expected_authoritative_contract_version: Any = NETPLAN_PRODUCTION_SOLVER_VERSION,
    expected_authoritative_status: Any = None,
) -> bool:
    """Validate NetPlan solve.result and authoritative production engine metadata."""
    exp_status = _normalized_netplan_solver_status(expected_solver_status)
    if (
        exp_status is None
        or not _nonempty_str(expected_solver_version)
        or expected_solver_version != NETPLAN_PRODUCTION_SOLVER_VERSION
    ):
        return False
    if not _nonempty_str(expected_model_version) or not _nonempty_str(expected_feature_version):
        return False
    if expected_modelled_classes is None or expected_unmodelled_classes is None:
        return False
    result = solve_obj.get("result")
    if not isinstance(result, dict):
        return False
    result_status = _normalized_netplan_solver_status(result.get("solver_status"))
    if result_status != exp_status:
        return False
    if result.get("infeasible") is not False:
        return False
    result_version = result.get("solver_version")
    if (
        not _nonempty_str(result_version)
        or result_version != expected_solver_version
        or result_version != NETPLAN_PRODUCTION_SOLVER_VERSION
    ):
        return False
    if _nonempty_string_list(result.get("modelled_constraint_classes")) != expected_modelled_classes:
        return False
    if _nonempty_string_list(result.get("unmodelled_constraint_classes")) != expected_unmodelled_classes:
        return False

    exec_meta = solve_obj.get("execution_metadata")
    if not isinstance(exec_meta, dict):
        return False
    mode = exec_meta.get("mode")
    if (
        not _nonempty_str(mode)
        or mode != NETPLAN_PRODUCTION_EXECUTION_MODE
        or (
            expected_execution_mode is not None
            and (
                not _nonempty_str(expected_execution_mode)
                or mode != expected_execution_mode
            )
        )
    ):
        return False
    if exec_meta.get("model_version") != expected_model_version:
        return False
    if exec_meta.get("feature_version") != expected_feature_version:
        return False

    raw_engines = exec_meta.get("engines")
    if not isinstance(raw_engines, dict):
        return False
    auth_engine = raw_engines.get("authoritative")
    if not isinstance(auth_engine, dict):
        return False
    contract_version = auth_engine.get("contract_version")
    if (
        not _nonempty_str(contract_version)
        or contract_version != expected_solver_version
        or contract_version != NETPLAN_PRODUCTION_SOLVER_VERSION
    ):
        return False
    if (
        expected_authoritative_contract_version is not None
        and (
            not _nonempty_str(expected_authoritative_contract_version)
            or contract_version != expected_authoritative_contract_version
        )
    ):
        return False
    auth_status = _normalized_netplan_solver_status(auth_engine.get("status"))
    if auth_status != exp_status:
        return False
    if (
        expected_authoritative_status is not None
        and _normalized_netplan_solver_status(expected_authoritative_status) != auth_status
    ):
        return False
    return True


def governance_outcome(action: str, body: Mapping[str, Any]) -> dict[str, str]:
    return {
        "status": {"approve": "approved", "return": "returned", "reject": "rejected"}.get(action, ""),
        "final_decision": {"approve": "Approved", "return": "Returned", "reject": "Rejected"}.get(action, ""),
        "audit_action": {"approve": "決策核准", "return": "決策退回", "reject": "決策駁回"}.get(action, ""),
        "reason": str(body.get("reason") or "").strip(),
    }


CANONICAL_EVIDENCE_EXPORT_FIELDS: frozenset[str] = frozenset(
    {
        "decision_id",
        "expected_decision_version",
        "sections",
        "reason",
        "from_time",
        "to_time",
        "format",
        "program_label",
        "expected_document_sha256",
    }
)


def _ledger_observer_coverage_problems(coverage: Any, *, label: str = "ledger") -> list[str]:
    """Delegate strictly to the single canonical ledger coverage owner."""
    from modules.opsboard.audit.application.evidence_general_read import (
        ledger_observer_coverage_problems,
    )

    return ledger_observer_coverage_problems(coverage, label=label)


def _ledger_observer_coverage_complete(coverage: Any) -> bool:
    """Delegate strictly to the single canonical ledger coverage owner."""
    from modules.opsboard.audit.application.evidence_general_read import (
        ledger_observer_coverage_complete,
    )

    return ledger_observer_coverage_complete(coverage)


OPERATOR_EVIDENCE_EXPORT_FIELDS: frozenset[str] = frozenset(
    {
        "dateFrom",
        "dateTo",
        "modules",
        "contents",
        "format",
        "decisionId",
        "expectedDecisionVersion",
        "reason",
        "programLabel",
        "expectedDocumentSha256",
        "retentionPolicy",
    }
)
CANONICAL_EVIDENCE_SECTIONS: frozenset[str] = frozenset({"decision_log", "audit"})
_OPERATOR_SECTION_MAP: Mapping[str, str] = {
    "decision_log": "decision_log",
    "decision log": "decision_log",
    "audit": "audit",
    "audit trail": "audit",
}
OPERATOR_EXPORT_RETENTION_CLASS = "audit-5y"
UNSUPPORTED_LEGACY_GOVERNANCE_EXPORT_BODY: Mapping[str, Any] = {
    "dateFrom": "2026-07-01",
    "dateTo": "2026-07-24",
    "modules": ["Govern"],
    "contents": ["Audit Trail"],
    "format": "PDF",
}


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse_governance_window_bound(value: Any, *, end_of_day: bool) -> datetime | None:
    """Mirror GovernanceService._parse_canonical_window UTC normalization."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 10 and "T" not in text and " " not in text:
        try:
            parsed_date = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
        if end_of_day:
            return datetime(
                parsed_date.year,
                parsed_date.month,
                parsed_date.day,
                23,
                59,
                59,
                999999,
                tzinfo=UTC,
            )
        return datetime(
            parsed_date.year,
            parsed_date.month,
            parsed_date.day,
            0,
            0,
            0,
            tzinfo=UTC,
        )
    return _parse_iso_datetime(text)


def _iso_instants_equal(left: Any, right: Any) -> bool:
    left_dt = _parse_iso_datetime(left)
    right_dt = _parse_iso_datetime(right)
    return left_dt is not None and right_dt is not None and left_dt == right_dt


def _map_operator_sections(raw_contents: Any) -> list[str]:
    if not isinstance(raw_contents, list):
        return []
    mapped: list[str] = []
    for item in raw_contents:
        if not isinstance(item, str):
            return []
        key = _OPERATOR_SECTION_MAP.get(item.strip().lower())
        if key is None:
            return []
        mapped.append(key)
    return mapped


def governance_export_outcome(
    body: Mapping[str, Any], *, decision_id: str | None = None
) -> dict[str, Any]:
    """Formal operator POST /api/v1/operator/governance/evidence-package contract."""
    raw_decision_id = body.get("decisionId")
    effective_decision_id = (
        raw_decision_id.strip()
        if isinstance(raw_decision_id, str) and raw_decision_id.strip()
        else (decision_id.strip() if isinstance(decision_id, str) and decision_id.strip() else "")
    )
    sections = _map_operator_sections(body.get("contents"))
    raw_reason = body.get("reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    parsed_from = _parse_governance_window_bound(body.get("dateFrom"), end_of_day=False)
    parsed_to = _parse_governance_window_bound(body.get("dateTo"), end_of_day=True)
    raw_fmt = body.get("format")
    fmt = raw_fmt.strip().lower() if isinstance(raw_fmt, str) else ""
    outcome: dict[str, Any] = {
        "decision_id": effective_decision_id,
        "expected_decision_version": body.get("expectedDecisionVersion"),
        "sections": sections,
        "reason": reason,
        "from_time": parsed_from.isoformat() if parsed_from is not None else "",
        "to_time": parsed_to.isoformat() if parsed_to is not None else "",
        "format": fmt,
    }
    if body.get("programLabel") is not None:
        raw_label = body.get("programLabel")
        outcome["program_label"] = raw_label.strip() if isinstance(raw_label, str) else raw_label
    if body.get("expectedDocumentSha256") is not None:
        outcome["expected_document_sha256"] = body["expectedDocumentSha256"]
    return outcome


def _audit_export_body_from_operator(
    body: Mapping[str, Any], *, decision_id: str
) -> dict[str, Any]:
    """Translate a validated operator EvidencePackagePayload to audit export shape."""
    normalized = governance_export_outcome(body, decision_id=decision_id)
    audit_body: dict[str, Any] = {
        "decision_id": normalized["decision_id"],
        "expected_decision_version": normalized["expected_decision_version"],
        "sections": list(normalized["sections"]),
        "reason": normalized["reason"],
        "from_time": normalized["from_time"],
        "to_time": normalized["to_time"],
        "format": normalized["format"],
    }
    if body.get("programLabel") is not None:
        audit_body["program_label"] = normalized["program_label"]
    if "expected_document_sha256" in normalized:
        audit_body["expected_document_sha256"] = normalized["expected_document_sha256"]
    return audit_body


def _governance_export_body_problems(
    body: Mapping[str, Any], *, expected_decision_id: str | None = None
) -> list[str]:
    problems: list[str] = []
    extra = sorted(set(body) - OPERATOR_EVIDENCE_EXPORT_FIELDS)
    if extra:
        problems.append(
            f"operator evidence export forbids authority/unknown fields: {extra}"
        )
    if body.get("modules") != ["SiteScore"]:
        problems.append("operator evidence export modules must be ['SiteScore']")
    raw_decision_id = body.get("decisionId")
    if raw_decision_id is not None:
        if not _nonempty_str(raw_decision_id) or raw_decision_id != raw_decision_id.strip():
            problems.append("operator evidence export decisionId must be a trimmed non-empty string")
        elif expected_decision_id is not None and raw_decision_id != expected_decision_id:
            problems.append("operator evidence export decisionId differs from records.evidence_decision_id")
    elif expected_decision_id is None:
        problems.append("operator evidence export requires decisionId")
    version = body.get("expectedDecisionVersion")
    if type(version) is not int or version < 1:
        problems.append("operator evidence export requires strict integer expectedDecisionVersion >= 1")
    raw_contents = body.get("contents")
    mapped_sections = _map_operator_sections(raw_contents)
    if (
        not isinstance(raw_contents, list)
        or not raw_contents
        or any(
            not isinstance(item, str) or not item.strip() or item != item.strip()
            for item in raw_contents
        )
        or len(mapped_sections) != len(raw_contents)
        or len(set(mapped_sections)) != len(mapped_sections)
    ):
        problems.append(
            "operator evidence export contents must select a unique non-empty subset of decision_log/audit"
        )
    raw_reason = body.get("reason")
    if not _nonempty_str(raw_reason) or raw_reason != raw_reason.strip():
        problems.append("operator evidence export requires a canonical trimmed reason")
    raw_from = body.get("dateFrom")
    raw_to = body.get("dateTo")
    parsed_from = (
        _parse_governance_window_bound(raw_from, end_of_day=False)
        if _nonempty_str(raw_from) and raw_from == raw_from.strip()
        else None
    )
    parsed_to = (
        _parse_governance_window_bound(raw_to, end_of_day=True)
        if _nonempty_str(raw_to) and raw_to == raw_to.strip()
        else None
    )
    if parsed_from is None or parsed_to is None:
        problems.append("operator evidence export requires valid ISO-8601 dateFrom and dateTo")
    elif parsed_from > parsed_to:
        problems.append("operator evidence export dateFrom must not be after dateTo")
    raw_fmt = body.get("format")
    if not _nonempty_str(raw_fmt) or raw_fmt != raw_fmt.strip() or raw_fmt.lower() != "json":
        problems.append("operator evidence export format must be 'json'")
    if body.get("programLabel") is not None:
        label = body.get("programLabel")
        if not _nonempty_str(label) or label != label.strip():
            problems.append("operator evidence export programLabel must be a trimmed non-empty string")
    if body.get("expectedDocumentSha256") is not None:
        doc_sha = body.get("expectedDocumentSha256")
        if not isinstance(doc_sha, str) or not HEX64_PATTERN.fullmatch(doc_sha):
            problems.append("operator evidence export expectedDocumentSha256 must be 64 lowercase hex")
    if body.get("retentionPolicy") is not None:
        retention = body.get("retentionPolicy")
        if retention != OPERATOR_EXPORT_RETENTION_CLASS:
            problems.append(
                f"operator evidence export retentionPolicy must be {OPERATOR_EXPORT_RETENTION_CLASS!r}"
            )
    return problems


def _governance_export_outcome_problems(
    outcome: Mapping[str, Any], *, expected_decision_id: str | None = None
) -> list[str]:
    problems: list[str] = []
    extra = sorted(set(outcome) - CANONICAL_EVIDENCE_EXPORT_FIELDS)
    if extra:
        problems.append(f"normalized governance export outcome has unexpected fields: {extra}")
    decision_id = outcome.get("decision_id")
    if not _nonempty_str(decision_id) or decision_id != decision_id.strip():
        problems.append("normalized governance export decision_id missing")
    elif expected_decision_id is not None and decision_id != expected_decision_id:
        problems.append("normalized governance export decision_id differs from records.evidence_decision_id")
    version = outcome.get("expected_decision_version")
    if type(version) is not int or version < 1:
        problems.append("normalized governance export expected_decision_version invalid")
    sections = outcome.get("sections")
    if (
        not isinstance(sections, list)
        or not sections
        or any(not isinstance(s, str) or s not in CANONICAL_EVIDENCE_SECTIONS for s in sections)
        or len(set(sections)) != len(sections)
    ):
        problems.append("normalized governance export sections invalid")
    reason = outcome.get("reason")
    if not _nonempty_str(reason) or reason != reason.strip():
        problems.append("normalized governance export reason invalid")
    parsed_from = _parse_iso_datetime(outcome.get("from_time"))
    parsed_to = _parse_iso_datetime(outcome.get("to_time"))
    if parsed_from is None or parsed_to is None or parsed_from > parsed_to:
        problems.append("normalized governance export window invalid")
    if outcome.get("format") != "json":
        problems.append("normalized governance export format must be 'json'")
    if "program_label" in outcome:
        label = outcome.get("program_label")
        if not _nonempty_str(label) or label != label.strip():
            problems.append("normalized governance export program_label invalid")
    if "expected_document_sha256" in outcome:
        doc_sha = outcome.get("expected_document_sha256")
        if not isinstance(doc_sha, str) or not HEX64_PATTERN.fullmatch(doc_sha):
            problems.append("normalized governance export expected_document_sha256 invalid")
    return problems


@dataclass(frozen=True)
class ExportFieldContract:
    """One formal governance export field.

    ``source`` names the formal projection input; ``binding`` names the value this
    export's field must equal.
    """

    kind: str
    nullable: bool
    source: str
    binding: str
    allowed: tuple[Any, ...] = ()
    optional: bool = False


EXPORT_FIELD_KINDS = frozenset(
    {
        "text",
        "nonempty_text",
        "trimmed_id",
        "hex64",
        "positive_int",
        "bool",
        "instant",
        "instant_range",
        "text_list",
        "object",
        "enum",
        "uuid",
        "uuid4_text",
    }
)

#: The field admits exactly its ``allowed`` value(s); its kind check is its binding.
EXPORT_BINDING_CONSTANT = "constant"
#: The object is a container; its own contract section binds every member.
EXPORT_BINDING_NESTED = "nested"
#: Monotonic pending -> delivered progression, checked by _export_delivery_transition_ok.
EXPORT_BINDING_DELIVERY = "delivery.progression"
#: ``history.<field>``: only the persisted operator history row can confirm the value.
#: That row's own contract field binds back with ``package.<field>``.
EXPORT_BINDING_HISTORY_PREFIX = "history."


def _export_field(
    kind: str,
    source: str,
    *,
    binding: str,
    nullable: bool = False,
    allowed: tuple[Any, ...] = (),
    optional: bool = False,
) -> ExportFieldContract:
    return ExportFieldContract(
        kind=kind,
        nullable=nullable,
        source=source,
        binding=binding,
        allowed=allowed,
        optional=optional,
    )


# Formal projection modules/opsboard/application/governance.py::_canonical_evidence_history_row
# served by GET /operator/governance/evidence-packages. Nullable only where the projection
# emits ``None`` (decision version, program label, digests from audit metadata, purge time).
OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "id": _export_field("trimmed_id", "record.export_id", binding="package.id"),
    "range": _export_field("instant_range", "record.period_start/period_end", binding="package.range"),
    "mod": _export_field("enum", "constant SiteScore", allowed=("SiteScore",), binding=EXPORT_BINDING_CONSTANT),
    "fmt": _export_field("enum", "constant json", allowed=("json",), binding=EXPORT_BINDING_CONSTANT),
    "t": _export_field("instant", "record.generated_at", binding="package.generatedAt"),
    "by": _export_field("trimmed_id", "record.requested_by", binding="package.actor"),
    "module": _export_field("enum", "constant SiteScore", allowed=("SiteScore",), binding=EXPORT_BINDING_CONSTANT),
    "entityRef": _export_field("trimmed_id", "record.program_id", binding="package.decisionId"),
    "decisionId": _export_field("trimmed_id", "record.program_id", binding="package.decisionId"),
    "decisionVersion": _export_field("positive_int", "bundle.selection.selector.expected_decision_version", nullable=True, binding="package.decisionVersion"),
    "sections": _export_field("text_list", "bundle.selection.selector.sections | audit metadata", binding="package.sections"),
    "reason": _export_field("text", "record.purpose", binding="package.reason"),
    "programLabel": _export_field("text", "bundle.selection.program_label | audit metadata", nullable=True, binding="package.programLabel"),
    "auditEventId": _export_field("trimmed_id", "record.audit_event_id", binding="package.auditEventId"),
    "correlationId": _export_field("trimmed_id", "record.correlation_id", binding="package.correlationId"),
    "sourceDigest": _export_field("hex64", "bundle.source_digest | audit metadata", nullable=True, binding="package.sourceDigest"),
    "artifactSha256": _export_field("hex64", "bundle.artifact_sha256 | audit metadata", nullable=True, binding="package.artifactSha256"),
    "bundleChecksum": _export_field("hex64", "record.bundle_checksum", binding="package.bundleChecksum"),
    "recordHash": _export_field("hex64", "record.record_hash", binding="package.recordHash"),
    "classification": _export_field("nonempty_text", "record.data_classification", binding="package.classification"),
    "retentionPolicy": _export_field("nonempty_text", "record.retention_class", binding="package.retentionPolicy"),
    "retainUntil": _export_field("instant", "record.retain_until", binding="package.retainUntil"),
    "legalHold": _export_field("bool", "record.legal_hold", binding="new_export.legal_hold"),
    "purgedAt": _export_field("instant", "record.purged_at", nullable=True, binding="new_export.purged_at"),
    "deliveryStatus": _export_field("enum", "delivery intent status", allowed=("pending", "delivered"), binding=EXPORT_BINDING_DELIVERY),
    "externalAcknowledged": _export_field("bool", "delivery intent receipt", binding=EXPORT_BINDING_DELIVERY),
    "downloadReady": _export_field("bool", "delivery intent status and purge", binding=EXPORT_BINDING_DELIVERY),
}

# Formal projection modules/opsboard/audit/application/evidence_general_read.py::_summary
# served by GET /audit/evidence/exports.
CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "export_id": _export_field("trimmed_id", "record.export_id", binding="package.id"),
    "decision_id": _export_field("trimmed_id", "record.program_id", binding="package.decisionId"),
    "reason": _export_field("text", "record.purpose", binding="package.reason"),
    "generated_at": _export_field("instant", "record.generated_at", binding="package.generatedAt"),
    "period_start": _export_field("instant", "record.period_start", binding="package.scope.dateFrom"),
    "period_end": _export_field("instant", "record.period_end", binding="package.scope.dateTo"),
    "classification": _export_field("nonempty_text", "record.data_classification", binding="package.classification"),
    "masked": _export_field("enum", "constant True", allowed=(True,), binding=EXPORT_BINDING_CONSTANT),
    "retain_until": _export_field("instant", "record.retain_until", binding="package.retainUntil"),
    "legal_hold": _export_field("bool", "record.legal_hold", binding="new_export.legal_hold"),
    "purged_at": _export_field("instant", "record.purged_at", nullable=True, binding="new_export.purged_at"),
    "delivery_status": _export_field("enum", "delivery intent status", allowed=("pending", "delivered"), binding=EXPORT_BINDING_DELIVERY),
    "external_acknowledged": _export_field("bool", "delivery intent receipt", binding=EXPORT_BINDING_DELIVERY),
    "download_ready": _export_field("bool", "delivery intent status and purge", binding=EXPORT_BINDING_DELIVERY),
}

# Formal projection modules/opsboard/application/governance.py::_canonical_export_package_record
# returned as ``package`` by POST /operator/governance/evidence-package. A fresh export is
# always confidential JSON, pending and unacknowledged, so those are constants here. The
# export, audit event and command receipt ids are all issued as ``str(uuid4())``. The history
# contracts above keep ``trimmed_id``: they also cover rows retained earlier, and the legacy
# exporter issued ``audit-export-<uuid>``.
GOVERNANCE_EXPORT_PACKAGE_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "id": _export_field("uuid4_text", "record.export_id", binding="export.export_id"),
    "file": _export_field("nonempty_text", "record.export_id + .json", binding="derived.file"),
    "size": _export_field("nonempty_text", "retained.artifact_bytes", binding="derived.size"),
    "range": _export_field("instant_range", "record.period_start/period_end", binding="authorized.window"),
    "scope": _export_field("object", "record period, modules and selected sections", binding=EXPORT_BINDING_NESTED),
    "format": _export_field("enum", "constant json", allowed=("json",), binding=EXPORT_BINDING_CONSTANT),
    "actor": _export_field("trimmed_id", "record.requested_by", binding="session.account_id"),
    "role": _export_field("nonempty_text", "verified export role", binding="session.operator_role"),
    "correlationId": _export_field("trimmed_id", "record.correlation_id", binding="write.correlation_id"),
    "retentionPolicy": _export_field(
        "enum", "record.retention_class", allowed=(OPERATOR_EXPORT_RETENTION_CLASS,), binding=EXPORT_BINDING_CONSTANT
    ),
    "generatedAt": _export_field("instant", "record.generated_at", binding="history.t"),
    "decisionId": _export_field("trimmed_id", "record.program_id", binding="authorized.decision_id"),
    "decisionVersion": _export_field(
        "positive_int",
        "bundle.selection.selector.expected_decision_version",
        nullable=True,
        binding="authorized.expected_decision_version",
    ),
    "sections": _export_field(
        "text_list", "bundle.selection.selector.sections | audit metadata", binding="authorized.sections"
    ),
    "reason": _export_field("text", "record.purpose", binding="authorized.reason"),
    "programLabel": _export_field(
        "text", "bundle.selection.program_label | audit metadata", nullable=True, binding="authorized.program_label"
    ),
    "auditEventId": _export_field("uuid4_text", "record.audit_event_id", binding="history.auditEventId"),
    "sourceDigest": _export_field(
        "hex64", "bundle.source_digest | audit metadata", nullable=True, binding="preflight.source_digest"
    ),
    "bundleChecksum": _export_field("hex64", "record.bundle_checksum", binding="history.bundleChecksum"),
    "recordHash": _export_field("hex64", "record.record_hash", binding="export.record_hash"),
    "artifactSha256": _export_field("hex64", "retained.artifact_sha256", binding="export.artifact_sha256"),
    "artifactBytes": _export_field("positive_int", "retained.artifact_bytes", binding="export.artifact_bytes"),
    "artifactMediaType": _export_field(
        "enum", "retained.artifact_media_type", allowed=("application/json",), binding=EXPORT_BINDING_CONSTANT
    ),
    "retainUntil": _export_field("instant", "record.retain_until", binding="history.retainUntil"),
    "classification": _export_field(
        "enum", "record.data_classification", allowed=("confidential",), binding=EXPORT_BINDING_CONSTANT
    ),
    "deliveryStatus": _export_field(
        "enum", "retained.delivery_status", allowed=("pending",), binding=EXPORT_BINDING_CONSTANT
    ),
    "externalAcknowledged": _export_field(
        "enum", "retained.external_acknowledged", allowed=(False,), binding=EXPORT_BINDING_CONSTANT
    ),
    "downloadReady": _export_field(
        "enum", "retained.download_ready", allowed=(False,), binding=EXPORT_BINDING_CONSTANT
    ),
    "receiptId": _export_field("uuid4_text", "retained.receipt_id", binding="export.receipt_id"),
}

# ``package.scope`` of the same projection.
GOVERNANCE_EXPORT_SCOPE_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "dateFrom": _export_field("instant", "record.period_start", binding="authorized.from_time"),
    "dateTo": _export_field("instant", "record.period_end", binding="authorized.to_time"),
    "modules": _export_field(
        "enum", "constant [SiteScore]", allowed=(["SiteScore"],), binding=EXPORT_BINDING_CONSTANT
    ),
    "contents": _export_field(
        "text_list", "bundle.selection.selector.sections | audit metadata", binding="authorized.sections"
    ),
}

# Retained export result (``export``): GeneralSiteScoreRetainedExport.export() in
# modules/opsboard/audit/application/evidence_general_retention.py.
GOVERNANCE_EXPORT_RESULT_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "export_id": _export_field("uuid4_text", "record.export_id", binding="package.id"),
    "record_hash": _export_field("hex64", "record.record_hash", binding="package.recordHash"),
    # The owner refuses to export a document whose digest differs from the authorized one.
    "artifact_sha256": _export_field(
        "hex64", "artifact sha256", binding="authorized.expected_document_sha256"
    ),
    "artifact_bytes": _export_field("positive_int", "artifact length", binding="package.artifactBytes"),
    "artifact_media_type": _export_field(
        "enum", "constant application/json", allowed=("application/json",), binding=EXPORT_BINDING_CONSTANT
    ),
    "delivery_status": _export_field(
        "enum", "constant pending", allowed=("pending",), binding=EXPORT_BINDING_CONSTANT
    ),
    "external_acknowledged": _export_field(
        "enum", "constant False", allowed=(False,), binding=EXPORT_BINDING_CONSTANT
    ),
    "download_ready": _export_field("enum", "constant False", allowed=(False,), binding=EXPORT_BINDING_CONSTANT),
    "receipt_id": _export_field("uuid4_text", "idempotency receipt", binding="package.receiptId"),
    "replayed": _export_field(
        "enum", "idempotency replay flag", allowed=(False,), binding=EXPORT_BINDING_CONSTANT
    ),
}

# Whole reply of POST /operator/governance/evidence-package.
GOVERNANCE_EXPORT_RESPONSE_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "package": _export_field("object", "_canonical_export_package_record", binding=EXPORT_BINDING_NESTED),
    "export": _export_field("object", "retained export result", binding=EXPORT_BINDING_NESTED),
    "correlation_id": _export_field("trimmed_id", "record.correlation_id", binding="write.correlation_id"),
    # Served only on a replay; a fresh write may at most deny it.
    "idempotentReplay": _export_field(
        "enum", "retained.replayed", allowed=(False,), optional=True, binding=EXPORT_BINDING_CONSTANT
    ),
}

#: The single POST export contract: dotted object path in the reply -> its fields. The runner
#: validates the served reply with it, the receipt keeps exactly these fields, and the gate
#: validates the kept copy with the same function.
GOVERNANCE_EXPORT_POST_CONTRACT: Mapping[str, Mapping[str, ExportFieldContract]] = {
    "": GOVERNANCE_EXPORT_RESPONSE_FIELD_CONTRACT,
    "package": GOVERNANCE_EXPORT_PACKAGE_FIELD_CONTRACT,
    "package.scope": GOVERNANCE_EXPORT_SCOPE_FIELD_CONTRACT,
    "export": GOVERNANCE_EXPORT_RESULT_FIELD_CONTRACT,
}

# Metadata of the canonical ``audit.evidence_export.v1`` event served by GET /audit/events,
# kept under the same names in the write's audit ref.
GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT: Mapping[str, ExportFieldContract] = {
    "tenant_id": _export_field("uuid", "actor.tenant_id", binding="scope.tenant_id"),
    "decision_id": _export_field("trimmed_id", "source.decision_id", binding="package.decisionId"),
    "selected_sections": _export_field("text_list", "selector.sections", binding="package.sections"),
    "program_label": _export_field(
        "text", "selection.program_label", nullable=True, binding="package.programLabel"
    ),
    "artifact_sha256": _export_field("hex64", "bundle.artifact_sha256", binding="package.artifactSha256"),
    "source_digest": _export_field("hex64", "source.source_digest", binding="package.sourceDigest"),
    "bundle_checksum": _export_field("hex64", "bundle.bundle_checksum", binding="package.bundleChecksum"),
    "classification": _export_field(
        "enum", "classification.name", allowed=("CONFIDENTIAL",), binding=EXPORT_BINDING_CONSTANT
    ),
    "masking_profile": _export_field(
        "enum", "constant masked", allowed=("masked",), binding=EXPORT_BINDING_CONSTANT
    ),
}


def _export_field_value_ok(rule: ExportFieldContract, value: Any) -> bool:
    kind = rule.kind
    if kind == "text":
        return isinstance(value, str)
    if kind == "nonempty_text":
        return _nonempty_str(value)
    if kind == "trimmed_id":
        return _nonempty_str(value) and value == value.strip()
    if kind == "hex64":
        return isinstance(value, str) and bool(HEX64_PATTERN.fullmatch(value))
    if kind == "positive_int":
        return type(value) is int and value >= 1
    if kind == "bool":
        return type(value) is bool
    if kind == "instant":
        return _parse_iso_datetime(value) is not None
    if kind == "instant_range":
        if not isinstance(value, str):
            return False
        parts = value.split(" – ")
        return len(parts) == 2 and all(_parse_iso_datetime(part) is not None for part in parts)
    if kind == "text_list":
        return isinstance(value, list) and all(_nonempty_str(item) for item in value)
    if kind == "object":
        return isinstance(value, Mapping)
    if kind == "enum":
        return any(type(value) is type(item) and value == item for item in rule.allowed)
    if kind == "uuid":
        return _canonical_uuid(value) is not None
    if kind == "uuid4_text":
        # Exactly as issued; _canonical_uuid also admits other versions, braces, urn: and upper case.
        return (
            isinstance(value, str)
            and value == _canonical_uuid(value)
            and UUID(value).version == 4
        )
    raise ValueError(f"unknown export field kind: {kind}")


def export_field_contract_violations(
    payload: Any,
    contract: Mapping[str, ExportFieldContract],
    *,
    label: str,
    exact_keys: bool,
) -> tuple[str, ...]:
    """Validate one formal export object against its field contract.

    The only type/format validator for the export POST reply, operator/canonical history
    rows and the export audit metadata. Codes are fixed ``<label>.<contract field>:<rule>`` strings and never
    contain served values or unapproved key names.
    """
    if not isinstance(payload, Mapping):
        return (f"{label}:not_object",)
    codes: list[str] = []
    if exact_keys and not set(payload.keys()) <= set(contract):
        codes.append(f"{label}:keys_not_approved")
    for name, rule in contract.items():
        if name not in payload:
            if not rule.optional:
                codes.append(f"{label}.{name}:missing")
            continue
        value = payload[name]
        if value is None:
            if not rule.nullable:
                codes.append(f"{label}.{name}:null_not_allowed")
            continue
        if not _export_field_value_ok(rule, value):
            codes.append(f"{label}.{name}:invalid_{rule.kind}")
    return tuple(codes)


def _export_bound_value_equal(rule: ExportFieldContract, value: Any, expected: Any) -> bool:
    if value is None or expected is None:
        return rule.nullable and value is None and expected is None
    if rule.kind == "instant":
        return _iso_instants_equal(value, expected)
    if rule.kind == "instant_range":
        served, wanted = value.split(" – "), str(expected).split(" – ")
        return len(wanted) == 2 and all(
            _iso_instants_equal(left, right) for left, right in zip(served, wanted, strict=True)
        )
    if rule.kind == "uuid":
        return _canonical_uuid(value) == _canonical_uuid(expected)
    return _same_json(value, expected)


def export_field_binding_violations(
    payload: Mapping[str, Any],
    contract: Mapping[str, ExportFieldContract],
    expected: Mapping[str, Any],
    *,
    label: str,
) -> tuple[str, ...]:
    """Bind contract-valid fields to ``expected`` (binding name -> value).

    A binding with no expected value is a violation, never a pass. Codes are fixed
    ``<label>.<contract field>:binding_mismatch`` strings.
    """
    return tuple(
        f"{label}.{name}:binding_mismatch"
        for name, rule in contract.items()
        if rule.binding
        not in {EXPORT_BINDING_CONSTANT, EXPORT_BINDING_NESTED, EXPORT_BINDING_DELIVERY}
        and not rule.binding.startswith(EXPORT_BINDING_HISTORY_PREFIX)
        and (
            rule.binding not in expected
            or not _export_bound_value_equal(rule, payload[name], expected[rule.binding])
        )
    )


def _export_package_bindings(package: Mapping[str, Any]) -> dict[str, Any]:
    """``package.*`` binding values of one validated POST package."""
    return {
        **{f"package.{name}": value for name, value in package.items()},
        **{
            f"package.scope.{name}": value
            for name, value in _as_dict(package.get("scope")).items()
        },
    }


def _export_delivery_state_ok(
    delivery_status: Any,
    external_ack: Any,
    download_ready: Any,
    *,
    purged: bool = False,
) -> bool:
    """Validate consistent retained-export delivery status flags."""
    if type(external_ack) is not bool or type(download_ready) is not bool:
        return False
    if delivery_status == "pending":
        return external_ack is False and download_ready is False
    if delivery_status == "delivered":
        return external_ack is True and download_ready is (not purged)
    return False


def _extract_export_delivery_snapshot(
    row: Any, *, operator_format: bool
) -> dict[str, Any] | None:
    """Normalize a contract-valid canonical or operator history row for delivery progression."""
    contract = (
        OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
        if operator_format
        else CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT
    )
    if export_field_contract_violations(
        row, contract, label="export_history_row", exact_keys=False
    ):
        return None
    if operator_format:
        period_start, period_end = row["range"].split(" – ")
        snapshot = {
            "export_id": row["id"],
            "decision_id": row["decisionId"],
            "reason": row["reason"],
            "generated_at": row["t"],
            "period_start": period_start,
            "period_end": period_end,
            "retain_until": row["retainUntil"],
            "legal_hold": row["legalHold"],
            "purged_at": row["purgedAt"],
            "delivery_status": row["deliveryStatus"],
            "external_acknowledged": row["externalAcknowledged"],
            "download_ready": row["downloadReady"],
        }
    else:
        snapshot = {
            key: row[key]
            for key in (
                "export_id",
                "decision_id",
                "reason",
                "generated_at",
                "period_start",
                "period_end",
                "retain_until",
                "legal_hold",
                "purged_at",
                "delivery_status",
                "external_acknowledged",
                "download_ready",
            )
        }
    if not _export_delivery_state_ok(
        snapshot["delivery_status"],
        snapshot["external_acknowledged"],
        snapshot["download_ready"],
        purged=(snapshot["purged_at"] is not None),
    ):
        return None
    return snapshot


def _export_delivery_transition_ok(
    earlier: Mapping[str, Any], later: Mapping[str, Any]
) -> bool:
    """Allow identical state or monotonic pending -> delivered for the same unpurged/unheld export."""
    purged_match = (
        earlier["purged_at"] is None and later["purged_at"] is None
    ) or (
        earlier["purged_at"] is not None
        and later["purged_at"] is not None
        and _iso_instants_equal(earlier["purged_at"], later["purged_at"])
    )
    if not (
        earlier["export_id"] == later["export_id"]
        and earlier["decision_id"] == later["decision_id"]
        and earlier["reason"] == later["reason"]
        and _iso_instants_equal(earlier["generated_at"], later["generated_at"])
        and _iso_instants_equal(earlier["period_start"], later["period_start"])
        and _iso_instants_equal(earlier["period_end"], later["period_end"])
        and _iso_instants_equal(earlier["retain_until"], later["retain_until"])
        and earlier["legal_hold"] == later["legal_hold"]
        and purged_match
    ):
        return False
    if earlier["delivery_status"] == later["delivery_status"]:
        return (
            earlier["external_acknowledged"] == later["external_acknowledged"]
            and earlier["download_ready"] == later["download_ready"]
        )
    return (
        earlier["delivery_status"] == "pending"
        and later["delivery_status"] == "delivered"
        and earlier["purged_at"] is None
        and later["purged_at"] is None
        and earlier["legal_hold"] is False
        and later["legal_hold"] is False
    )


def _export_history_sequence_delivery_ok(
    earlier_rows: Any,
    later_rows: Any,
    *,
    earlier_operator: bool,
    later_operator: bool,
) -> bool:
    """Validate monotonic delivery progression across sequential canonical/operator readbacks."""
    if (
        not _object_rows(earlier_rows)
        or not _object_rows(later_rows)
        or len(earlier_rows) != len(later_rows)
    ):
        return False
    earlier_by_id: dict[str, dict[str, Any]] = {}
    for row in earlier_rows:
        snap = _extract_export_delivery_snapshot(row, operator_format=earlier_operator)
        if snap is None or snap["export_id"] in earlier_by_id:
            return False
        earlier_by_id[snap["export_id"]] = snap
    later_by_id: dict[str, dict[str, Any]] = {}
    for row in later_rows:
        snap = _extract_export_delivery_snapshot(row, operator_format=later_operator)
        if snap is None or snap["export_id"] in later_by_id:
            return False
        later_by_id[snap["export_id"]] = snap
    if set(earlier_by_id.keys()) != set(later_by_id.keys()):
        return False
    return all(
        _export_delivery_transition_ok(earlier_by_id[eid], later_by_id[eid])
        for eid in earlier_by_id
    )


def _export_history_row_unchanged_or_delivered(
    before_row: Any,
    after_row: Any,
    *,
    operator_format: bool,
) -> bool:
    """Allow an existing export row to stay identical or transition pending -> delivered."""
    if not isinstance(before_row, Mapping) or not isinstance(after_row, Mapping):
        return False
    if set(before_row.keys()) != set(after_row.keys()):
        return False
    earlier = _extract_export_delivery_snapshot(before_row, operator_format=operator_format)
    later = _extract_export_delivery_snapshot(after_row, operator_format=operator_format)
    if earlier is None or later is None:
        return False
    if not _export_delivery_transition_ok(earlier, later):
        return False
    if operator_format:
        delivery_keys = {"deliveryStatus", "externalAcknowledged", "downloadReady"}
    else:
        delivery_keys = {"delivery_status", "external_acknowledged", "download_ready"}
    return all(
        after_row[key] == before_row[key]
        for key in before_row.keys()
        if key not in delivery_keys
    )


def _export_history_rows_unchanged_or_delivered(
    before_rows: Any,
    after_rows: Any,
    *,
    operator_format: bool,
) -> bool:
    """Validate existing history rows kept identity/order modulo pending -> delivered."""
    return (
        _object_rows(before_rows)
        and _object_rows(after_rows)
        and len(before_rows) == len(after_rows)
        and all(
            _export_history_row_unchanged_or_delivered(
                before_row, after_row, operator_format=operator_format
            )
            for before_row, after_row in zip(before_rows, after_rows, strict=True)
        )
    )


def _export_history_has_forbidden_decision(
    rows: Any, *, operator_format: bool, forbidden_decision_id: Any
) -> bool:
    if not _object_rows(rows) or not _nonempty_str(forbidden_decision_id):
        return False
    if operator_format:
        return any(
            row.get("decisionId") == forbidden_decision_id
            or row.get("entityRef") == forbidden_decision_id
            for row in rows
        )
    return any(row.get("decision_id") == forbidden_decision_id for row in rows)


def _export_history_row_approved(
    row: Any, *, operator_format: bool, expected_actor: Any = None
) -> bool:
    """Validate one export history row against its formal field contract before saving."""
    if not isinstance(row, Mapping) or _forbidden_keys(row):
        return False
    contract = (
        OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
        if operator_format
        else CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT
    )
    if export_field_contract_violations(
        row, contract, label="export_history_row", exact_keys=True
    ):
        return False
    if _extract_export_delivery_snapshot(row, operator_format=operator_format) is None:
        return False
    if not operator_format:
        return True
    return row["entityRef"] == row["decisionId"] and (
        expected_actor is None
        or (_nonempty_str(expected_actor) and row["by"] == expected_actor)
    )


def _export_history_rows_keys_approved(
    rows: Any, *, operator_format: bool, expected_actor: Any = None
) -> bool:
    return (
        _object_rows(rows)
        and not _forbidden_keys(rows)
        and all(
            _export_history_row_approved(
                row, operator_format=operator_format, expected_actor=expected_actor
            )
            for row in rows
        )
    )


def _export_history_ids(rows: Any, *, operator_format: bool) -> set[str]:
    if not _object_rows(rows):
        return set()
    id_key = "id" if operator_format else "export_id"
    return {
        row[id_key].strip()
        for row in rows
        if isinstance(row.get(id_key), str) and row[id_key].strip()
    }


def _export_histories_disjoint(
    home_histories: list[tuple[Any, bool]] | tuple[tuple[Any, bool], ...],
    foreign_histories: list[tuple[Any, bool]] | tuple[tuple[Any, bool], ...],
) -> bool:
    home_ids: set[str] = set()
    for rows, is_op in home_histories:
        home_ids.update(_export_history_ids(rows, operator_format=is_op))
    foreign_ids: set[str] = set()
    for rows, is_op in foreign_histories:
        foreign_ids.update(_export_history_ids(rows, operator_format=is_op))
    return home_ids.isdisjoint(foreign_ids)


def _new_export_history_row_ok(
    row: Any, *, operator_format: bool, package: Mapping[str, Any]
) -> bool:
    """The one new history row must be the export the validated POST package describes."""
    if not _export_history_rows_keys_approved([row], operator_format=operator_format):
        return False
    return not export_field_binding_violations(
        row,
        OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
        if operator_format
        else CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT,
        {
            **_export_package_bindings(package),
            "new_export.legal_hold": False,
            "new_export.purged_at": None,
        },
        label="new_export_history_row",
    )


def _server_selected_operator_role(account_id: Any, roles: Any) -> str | None:
    """The console role the API's own selector gives this session without a role header."""
    from types import SimpleNamespace

    from apps.api.oday_api.security.dependencies import _select_operator_role
    from shared.auth import Principal, Role

    if (
        not _nonempty_str(account_id)
        or not isinstance(roles, (list, tuple))
        or not all(isinstance(role, str) for role in roles)
    ):
        return None
    selected, _denied = _select_operator_role(
        SimpleNamespace(headers={}),
        Principal(
            subject_id=account_id,
            roles=frozenset(Role(role) for role in roles if role in Role._value2member_map_),
        ),
    )
    return selected


@dataclass(frozen=True)
class GovernanceExportMetadataValidation:
    """Single POST export contract validation result (validate-before-store)."""

    ok: bool
    #: Every contract field as served; empty unless ``ok``.
    evidence: dict[str, Any]
    #: Identifiers later steps bind to, derived from ``evidence``; empty unless ``ok``.
    captured: dict[str, str]
    reasons: tuple[str, ...]
    dependency: str


def validate_governance_export_response_metadata(
    payload: Any,
    *,
    tenant_id: Any,
    expected_actor: Any,
    expected_actor_roles: Any,
    expected_correlation_id: Any,
    expected_source_digest: Any,
    expected_export: Mapping[str, Any],
) -> GovernanceExportMetadataValidation:
    """Validate one POST /operator/governance/evidence-package reply.

    The runner passes the served reply before saving anything; the receipt gate passes the
    saved ``evidence``. Returns fixed error codes only: served values and unapproved key
    names are never interpolated, and ``evidence``/``captured`` are empty on failure.
    """
    payload = _as_dict(payload)
    reasons: list[str] = []
    normalized_tenant = _canonical_uuid(tenant_id)
    tenant_bad = False
    if normalized_tenant is None:
        reasons.append("export_response_tenant_invalid")
    elif _payload_tenant_mismatch(payload, normalized_tenant):
        tenant_bad = True
        reasons.append("export_response_foreign_tenant")
    export_markers = bool(find_surrogate_values(payload))
    if export_markers:
        reasons.append("export_response_surrogate_values_present")
    forbidden_keys = bool(_forbidden_keys(payload))
    if forbidden_keys:
        reasons.append("export_response_forbidden_keys_present")

    sections = {
        path or "response": (dig(payload, path) if path else payload, contract)
        for path, contract in GOVERNANCE_EXPORT_POST_CONTRACT.items()
    }
    contract_codes = [
        code
        for label, (section, contract) in sections.items()
        for code in export_field_contract_violations(
            section, contract, label=label, exact_keys=True
        )
    ]
    reasons.extend(contract_codes)
    package = _as_dict(payload.get("package"))
    export = _as_dict(payload.get("export"))
    if not contract_codes:
        # Bindings only run on contract-valid values. An unresolvable expected value is
        # left out so that its field is refused instead of matching a served null.
        expected = {
            name: value
            for name, value in {
                **{f"authorized.{name}": value for name, value in expected_export.items()},
                "authorized.window": (
                    f"{expected_export.get('from_time')} – {expected_export.get('to_time')}"
                ),
                "session.account_id": expected_actor,
                "session.operator_role": _server_selected_operator_role(
                    expected_actor, expected_actor_roles
                ),
                "write.correlation_id": expected_correlation_id,
                "preflight.source_digest": expected_source_digest,
                "derived.file": f"{export['export_id']}.json",
                "derived.size": f"{export['artifact_bytes']} B",
                **{f"export.{name}": value for name, value in export.items()},
                **_export_package_bindings(package),
            }.items()
            if value is not None
        }
        # An export authorized without a label must be served without one.
        expected.setdefault("authorized.program_label", None)
        # The document digest is an optional condition; without it the package must agree.
        expected.setdefault("authorized.expected_document_sha256", package["artifactSha256"])
        for label, (section, contract) in sections.items():
            reasons.extend(
                export_field_binding_violations(section, contract, expected, label=label)
            )

    dependency = (
        "tenant-isolation"
        if tenant_bad
        else ("data-binding" if (export_markers or forbidden_keys) else "business-write")
    )
    if reasons:
        return GovernanceExportMetadataValidation(
            ok=False, evidence={}, captured={}, reasons=tuple(reasons), dependency=dependency
        )
    return GovernanceExportMetadataValidation(
        ok=True,
        evidence=copy.deepcopy(dict(payload)),
        captured={
            "evidence_export_id": package["id"],
            "evidence_export_audit_event_id": package["auditEventId"],
            "evidence_export_source_digest": package["sourceDigest"],
            "evidence_export_bundle_checksum": package["bundleChecksum"],
            "evidence_export_artifact_sha256": package["artifactSha256"],
            "evidence_export_record_hash": package["recordHash"],
        },
        reasons=(),
        dependency=dependency,
    )


@dataclass(frozen=True)
class GovernanceExportHistoryEvaluation:
    """Single shared evaluation result used by both runner and receipt gate."""

    ok: bool
    reasons: tuple[str, ...]
    dependency: str
    tenant_bad: bool = False
    foreign_decision: bool = False
    shared_export_id: bool = False
    unapproved_fields: bool = False
    verified_count: int | None = None
    verified_correlation_id: str | None = None


def evaluate_governance_export_history(
    rows: Any,
    *,
    operator_format: bool,
    tenant_id: Any,
    forbidden_decision_id: Any,
    expected_actor: Any = None,
    opposite_tenant_histories: Sequence[tuple[Any, bool]] = (),
    payload: Mapping[str, Any] | None = None,
    status: int | None = 200,
    failed: bool = False,
    recorded_count: Any = None,
    require_recorded_count: bool = False,
    expected_correlation_id: Any = None,
    recorded_correlation_id: Any = None,
    require_recorded_correlation_id: bool = False,
    baseline_rows: Any = None,
    prev_same_format_rows: Any = None,
    prev_sequence_rows: Any = None,
    prev_sequence_operator: bool | None = None,
    expected_new_export: Mapping[str, Any] | None = None,
    default_dependency: str = "durable-readback",
    label: str = "export_history",
) -> GovernanceExportHistoryEvaluation:
    """Evaluate one governance export history snapshot with one shared rule set.

    ``expected_new_export`` is the validated POST ``package`` this history must add.

    All diagnostic strings are fixed labels; raw payload/row values are never
    included so failure receipts cannot leak unapproved history fragments.
    """
    reasons: list[str] = []
    effective_payload: Mapping[str, Any] = (
        payload
        if payload is not None
        else ({"items": rows} if operator_format else {"exports": rows})
    )
    normalized_tenant = _canonical_uuid(tenant_id)
    markers = False
    forbidden_keys = False
    tenant_bad = False
    unapproved_rows = False
    foreign_decision = False
    shared_export_id = False
    operator_envelope_bad = False
    verified_count_val: int | None = None
    verified_corr_val: str | None = None

    if failed or status != 200:
        reasons.append(f"{label}:unreadable(status={status})")
    if normalized_tenant is None:
        reasons.append(f"{label}:tenant_invalid")
    actor_uuid = _canonical_uuid(expected_actor) if operator_format else None
    if operator_format and actor_uuid is None:
        reasons.append(f"{label}:expected_actor_invalid")
    if not failed:
        markers = bool(find_surrogate_values(effective_payload))
        if markers:
            reasons.append(f"{label}:surrogate_values_present")
        forbidden_keys = bool(_forbidden_keys(effective_payload))
        if forbidden_keys:
            reasons.append(f"{label}:forbidden_keys_present")
        if normalized_tenant is not None and _payload_tenant_mismatch(
            effective_payload, normalized_tenant
        ):
            tenant_bad = True
            reasons.append(f"{label}:tenant_mismatch")

    rows_ok = _object_rows(rows)
    if not rows_ok:
        reasons.append(f"{label}:rows_not_object_array")
    else:
        if require_recorded_count and (
            type(recorded_count) is not int or recorded_count != len(rows)
        ):
            reasons.append(f"{label}:recorded_count_mismatch")
        if (
            operator_format
            and actor_uuid is not None
            and any(row.get("by") != expected_actor for row in rows)
        ):
            unapproved_rows = True
            reasons.append(f"{label}:operator_row_actor_mismatch")
        if not _export_history_rows_keys_approved(
            rows,
            operator_format=operator_format,
            expected_actor=expected_actor if operator_format else None,
        ):
            unapproved_rows = True
            reasons.append(f"{label}:unapproved_fields")
        if _export_history_has_forbidden_decision(
            rows,
            operator_format=operator_format,
            forbidden_decision_id=forbidden_decision_id,
        ):
            foreign_decision = True
            reasons.append(f"{label}:foreign_decision_visible")
        if opposite_tenant_histories and not _export_histories_disjoint(
            [(rows, operator_format)], list(opposite_tenant_histories)
        ):
            shared_export_id = True
            reasons.append(f"{label}:shared_export_id")

        if expected_new_export is not None:
            id_key = "id" if operator_format else "export_id"
            export_id = expected_new_export.get("id")
            if not _object_rows(baseline_rows):
                reasons.append(f"{label}:baseline_invalid")
            elif len(rows) != len(baseline_rows) + 1 or any(
                item.get(id_key) == export_id for item in baseline_rows
            ):
                reasons.append(f"{label}:expected_exactly_one_new_export")
            matched = [item for item in rows if item.get(id_key) == export_id]
            prior_rows = [item for item in rows if item.get(id_key) != export_id]
            if len(matched) != 1:
                reasons.append(f"{label}:new_export_missing_or_duplicate")
            if not unapproved_rows:
                if prev_same_format_rows is not None and not _export_history_rows_unchanged_or_delivered(
                    prev_same_format_rows,
                    prior_rows,
                    operator_format=operator_format,
                ):
                    reasons.append(f"{label}:prior_rows_changed_or_regressed")
                if prev_sequence_rows is not None:
                    seq_later = rows if operator_format else prior_rows
                    if not _export_history_sequence_delivery_ok(
                        prev_sequence_rows,
                        seq_later,
                        earlier_operator=bool(prev_sequence_operator),
                        later_operator=operator_format,
                    ):
                        reasons.append(f"{label}:delivery_sequence_regressed")
                if len(matched) == 1 and not _new_export_history_row_ok(
                    matched[0], operator_format=operator_format, package=expected_new_export
                ):
                    reasons.append(f"{label}:new_export_binding_invalid")
        elif baseline_rows is not None:
            if not _object_rows(baseline_rows) or len(rows) != len(baseline_rows):
                reasons.append(f"{label}:row_count_changed")
            if not unapproved_rows:
                if prev_same_format_rows is not None and not _export_history_rows_unchanged_or_delivered(
                    prev_same_format_rows,
                    rows,
                    operator_format=operator_format,
                ):
                    reasons.append(f"{label}:rows_changed_or_regressed")
                if prev_sequence_rows is not None and not _export_history_sequence_delivery_ok(
                    prev_sequence_rows,
                    rows,
                    earlier_operator=bool(prev_sequence_operator),
                    later_operator=operator_format,
                ):
                    reasons.append(f"{label}:delivery_sequence_regressed")
        elif prev_sequence_rows is not None and not unapproved_rows:
            if not _export_history_sequence_delivery_ok(
                prev_sequence_rows,
                rows,
                earlier_operator=bool(prev_sequence_operator),
                later_operator=operator_format,
            ):
                reasons.append(f"{label}:delivery_sequence_regressed")

    if operator_format and payload is not None and not failed and status == 200:
        payload_count = payload.get("count")
        if rows_ok and type(payload_count) is int and payload_count == len(rows):
            verified_count_val = payload_count
        else:
            operator_envelope_bad = True
            reasons.append(f"{label}:operator_count_mismatch")
        payload_corr = payload.get("correlation_id")
        corr_ok = _nonempty_str(payload_corr) and payload_corr == payload_corr.strip()
        if corr_ok and expected_correlation_id is not None:
            corr_ok = (
                _nonempty_str(expected_correlation_id)
                and expected_correlation_id == expected_correlation_id.strip()
                and payload_corr == expected_correlation_id
            )
        if corr_ok:
            verified_corr_val = payload_corr
        else:
            operator_envelope_bad = True
            reasons.append(f"{label}:operator_correlation_mismatch")
    elif payload is None:
        if rows_ok:
            if require_recorded_count:
                if type(recorded_count) is int and recorded_count == len(rows):
                    verified_count_val = recorded_count
            else:
                verified_count_val = len(rows)
        if operator_format and require_recorded_correlation_id:
            rec_corr_ok = (
                _nonempty_str(recorded_correlation_id)
                and recorded_correlation_id == recorded_correlation_id.strip()
            )
            if rec_corr_ok and expected_correlation_id is not None:
                rec_corr_ok = (
                    _nonempty_str(expected_correlation_id)
                    and expected_correlation_id == expected_correlation_id.strip()
                    and recorded_correlation_id == expected_correlation_id
                )
            if rec_corr_ok:
                verified_corr_val = recorded_correlation_id
            else:
                operator_envelope_bad = True
                reasons.append(f"{label}:recorded_correlation_invalid")

    dependency = (
        "tenant-isolation"
        if (tenant_bad or foreign_decision or shared_export_id)
        else (
            "data-binding"
            if (markers or forbidden_keys or unapproved_rows or operator_envelope_bad)
            else default_dependency
        )
    )
    ok = not reasons
    return GovernanceExportHistoryEvaluation(
        ok=ok,
        reasons=tuple(reasons),
        dependency=dependency,
        tenant_bad=tenant_bad,
        foreign_decision=foreign_decision,
        shared_export_id=shared_export_id,
        unapproved_fields=bool(forbidden_keys or unapproved_rows),
        verified_count=verified_count_val if ok else None,
        verified_correlation_id=verified_corr_val if ok else None,
    )


def _payload_tenant_mismatch(value: Any, tenant_id: str) -> bool:
    """Return True if any explicit tenant_id/tenantId on payload or items differs."""
    if not isinstance(value, Mapping):
        return False
    for key in ("tenant_id", "tenantId"):
        if key in value and value[key] is not None:
            if _canonical_uuid(value[key]) != tenant_id:
                return True
    for nested_key in ("package",):
        nested = value.get(nested_key)
        if isinstance(nested, Mapping) and _payload_tenant_mismatch(nested, tenant_id):
            return True
    for list_key in ("items", "exports", "sources"):
        items = value.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping) and _payload_tenant_mismatch(item, tenant_id):
                    return True
    return False


def operations_expected_state(
    before: Mapping[str, Any], action: str, body: Mapping[str, Any],
) -> dict[str, Any]:
    """Canonical StoreOpsService outcomes, excluding clocks and unrelated audit."""
    expected = dict(before)
    if action == "transfer":
        expected["issue.ownerRoleId"] = str(body.get("targetRoleId") or before.get("issue.ownerRoleId"))
        owner = str(body.get("targetOwnerName") or "").strip()
        if owner:
            expected["issue.ownerName"] = owner
    elif action == "triage":
        expected["issue.status"] = "waitingevidence" if body.get("needEvidence") or body.get("decision") == "needEvidence" else "triaged"
        severity = body.get("severity")
        if isinstance(severity, str) and severity in STORE_OPS_ISSUE_SEVERITIES:
            expected["issue.severity"] = severity
    elif action == "assign":
        expected["issue.status"] = "assigned"
        for name in ("ownerRoleId", "ownerName", "slaDueAt"):
            value = body.get(name)
            if value:
                expected[f"issue.{name}"] = str(value).strip() if name != "ownerRoleId" else str(value)
    elif action == "actions":
        expected["issue.status"] = "waitingapproval" if body.get("requiresApproval") else "inprogress"
    elif action == "field-report":
        expected["issue.status"] = "waitingevidence" if body.get("checklistStatus") == "blocked" else "observing"
    elif action == "outcome":
        outcome = body.get("outcome")
        expected["issue.status"] = (
            "closed"
            if outcome == "effective" and body.get("closeIssue")
            else "escalated"
            if isinstance(outcome, str) and outcome in {"ineffective", "inconclusive"}
            else "outcomeready"
        )
    elif action == "escalate":
        expected["issue.status"] = "escalated"
        if body.get("target") == "growth":
            expected["issue.relatedGrowthId"] = "growth"
    return expected


def priceops_expected_transition(
    action: str, decision: str | None = None
) -> tuple[frozenset[str], str] | None:
    if action == "simulate":
        return frozenset({"candidate", "adjust"}), "simulated"
    if action == "optimize":
        return frozenset({"simulated"}), "optimized"
    if action == "submit":
        return frozenset({"optimized"}), "pending_approval"
    if action == "approve":
        normalized = str(decision or "").strip().lower()
        if normalized in {"approved", "approve"}:
            return frozenset({"pending_approval"}), "approved_for_pilot"
        if normalized in {"rejected", "reject"}:
            return frozenset({"pending_approval"}), "stop"
        return None
    if action == "activate":
        return frozenset({"approved_for_pilot"}), "active"
    return None


def priceops_outcome_valid(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    *,
    action: str,
    expected_actor: Any,
    expected_reason: str | None,
    decision: str | None,
    correlation_id: Any,
) -> bool:
    expected_actor_id = _canonical_uuid(expected_actor)
    if expected_actor_id is None:
        return False
    transition = priceops_expected_transition(action, decision)
    if transition is None:
        return False
    allowed_from, expected_to = transition
    before_status = before_state.get("status")
    after_status = after_state.get("status")
    if (
        not _nonempty_str(before_status)
        or before_status not in allowed_from
        or not _nonempty_str(after_status)
        or after_status != expected_to
    ):
        return False
    before_history = before_state.get("status_history")
    after_history = after_state.get("status_history")
    if (
        not isinstance(before_history, list)
        or not isinstance(after_history, list)
        or len(after_history) != len(before_history) + 1
        or not _same_json(after_history[: len(before_history)], before_history)
    ):
        return False
    new_row = after_history[-1]
    if not isinstance(new_row, dict):
        return False
    if (
        new_row.get("from_status") != before_status
        or new_row.get("to_status") != expected_to
        or new_row.get("actor") != expected_actor_id
        or not _nonempty_str(new_row.get("occurred_at"))
        or not _nonempty_str(new_row.get("reason"))
        or not _nonempty_str(expected_reason)
        or new_row.get("reason") != expected_reason
    ):
        return False
    if action in {"submit", "activate"} and (
        not _nonempty_str(correlation_id) or new_row.get("correlation_id") != correlation_id
    ):
        return False
    before_items = before_state.get("items")
    after_items = after_state.get("items")
    if not _priceops_items_valid(before_items) or not _same_json(after_items, before_items):
        return False
    return True


def _priceops_decision(decision: Any) -> str | None:
    """The stored decision for an authorized ``decision`` body value."""

    if not isinstance(decision, str):
        return None
    return {
        "approve": "approved",
        "approved": "approved",
        "reject": "rejected",
        "rejected": "rejected",
    }.get(decision.strip().lower())


def priceops_separation_ok(decision: Any, created_by: Any, approver: Any) -> bool:
    """Mirror ``PriceOpsService.approval_actor_blockers`` in production mode.

    An approval needs a verified plan creator who is not the approver. The
    service lets a creator reject their own plan, so a rejection does not.
    """

    normalized = _priceops_decision(decision)
    if normalized == "rejected":
        return _canonical_uuid(approver) is not None
    creator_id, approver_id = _canonical_uuid(created_by), _canonical_uuid(approver)
    return (
        normalized == "approved"
        and creator_id is not None
        and approver_id is not None
        and creator_id != approver_id
    )


def priceops_approval_record_valid(
    record: Any,
    *,
    decision: Any,
    plan_id: Any,
    expected_actor: Any,
    expected_reason: Any,
    before_rows: Any,
) -> bool:
    """The approve response must be one new decision by the authorized approver."""

    return (
        isinstance(record, dict)
        and all(_nonempty_str(record.get(key)) for key in PRICEOPS_APPROVAL_FIELDS)
        and isinstance(before_rows, list)
        and all(
            isinstance(row, dict)
            and _nonempty_str(row.get("decision_id"))
            and row["decision_id"] != record["decision_id"]
            for row in before_rows
        )
        and _priceops_decision(decision) is not None
        and record["decision"] == _priceops_decision(decision)
        and record["plan_id"] == plan_id
        and _canonical_uuid(expected_actor) is not None
        and record["actor_id"] == _canonical_uuid(expected_actor)
        and record["decision_reason"] == expected_reason
        and record["policy_version"] == PRICEOPS_POLICY_VERSION
        and _parse_aware_datetime(record["approved_at"]) is not None
    )


def priceops_trail_ok(state: Mapping[str, Any], *, plan_id: Any) -> bool:
    """The plan's status, its moves and its approvals are one native history.

    Every status is reached one move at a time from ``candidate``, and every
    decision moved the plan at the instant its one ApprovalRecord was stored.
    So an ``approved_for_pilot`` plan holds this round's independent approval.
    """

    moves, approvals = state.get("status_history"), state.get("approvals")
    if (
        not isinstance(moves, list)
        or not isinstance(approvals, list)
        or not all(isinstance(row, dict) for row in [*moves, *approvals])
    ):
        return False
    status, reached_at = "candidate", None
    for move in moves:
        to_status, moved_at = move.get("to_status"), _parse_aware_datetime(move.get("occurred_at"))
        if (
            status == "stop"
            or move.get("from_status") != status
            or to_status not in ("stop", PRICEOPS_NEXT_STATUS[status])
            or moved_at is None
            or (reached_at is not None and moved_at < reached_at)
            or not _nonempty_str(move.get("actor"))
            or not _nonempty_str(move.get("reason"))
        ):
            return False
        status, reached_at = to_status, moved_at
    decided = [move for move in moves if move["from_status"] == "pending_approval"]

    def records(move: Mapping[str, Any]) -> list[int]:
        decision = "rejected" if move["to_status"] == "stop" else "approved"
        return [
            index
            for index, row in enumerate(approvals)
            if priceops_separation_ok(decision, state.get("created_by"), row.get("actor_id"))
            and priceops_approval_record_valid(
                row,
                decision=decision,
                plan_id=plan_id,
                expected_actor=move["actor"],
                expected_reason=move["reason"],
                before_rows=[*approvals[:index], *approvals[index + 1 :]],
            )
            and _parse_aware_datetime(row["approved_at"])
            == _parse_aware_datetime(move["occurred_at"])
        ]

    return (
        state.get("status") == status
        and len(approvals) == len(decided)
        and all(len(records(move)) == 1 for move in decided)
    )


def priceops_approvals_valid(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    *,
    action: str,
    decision: Any,
    plan_id: Any,
    expected_actor: Any,
    expected_reason: Any,
    written_record: Any,
) -> bool:
    """Durable approvals: exactly this decision added, or nothing changed.

    Both reads must also explain their own status; see ``priceops_trail_ok``.
    """

    before_rows, after_rows = before_state.get("approvals"), after_state.get("approvals")
    if (
        not isinstance(before_rows, list)
        or not isinstance(after_rows, list)
        or not all(isinstance(row, dict) for row in [*before_rows, *after_rows])
        or after_state.get("created_by") != before_state.get("created_by")
        or not priceops_trail_ok(before_state, plan_id=plan_id)
        or not priceops_trail_ok(after_state, plan_id=plan_id)
    ):
        return False

    def ordered(rows: list[Any]) -> list[str]:
        return sorted(json.dumps(row, sort_keys=True, default=str) for row in rows)

    if action != "approve":
        return written_record is None and ordered(after_rows) == ordered(before_rows)
    if not priceops_separation_ok(
        decision, before_state.get("created_by"), expected_actor
    ) or not priceops_approval_record_valid(
        written_record,
        decision=decision,
        plan_id=plan_id,
        expected_actor=expected_actor,
        expected_reason=expected_reason,
        before_rows=before_rows,
    ):
        return False
    history = after_state.get("status_history")
    moved = _as_dict(history[-1]) if isinstance(history, list) and history else {}
    moved_at = _parse_aware_datetime(moved.get("occurred_at"))
    added = [row for row in after_rows if row.get("decision_id") == written_record["decision_id"]]
    return (
        len(added) == 1
        and {key: added[0].get(key) for key in PRICEOPS_APPROVAL_FIELDS}
        == {key: written_record.get(key) for key in PRICEOPS_APPROVAL_FIELDS}
        and ordered([row for row in after_rows if row is not added[0]]) == ordered(before_rows)
        # The service stores the decision and its status move at one instant.
        and moved_at is not None
        and moved_at == _parse_aware_datetime(written_record["approved_at"])
    )


def priceops_written_result(action: Any, reply: Mapping[str, Any]) -> Any:
    """The computed result inside a simulate, optimize or activate reply."""

    if action == "activate":
        return reply.get("execution")
    return {k: v for k, v in reply.items() if k not in {"audit_event_id", "correlation_id"}}


def _finite_numbers(row: Mapping[str, Any], *names: str) -> bool:
    return all(
        type(row.get(name)) in {int, float} and -math.inf < row[name] < math.inf for name in names
    )


def priceops_optimization_valid(optimization: Any, *, plan_id: Any, plan_items: Any) -> bool:
    """A production optimization of this plan's own items and sources.

    The one rule for an optimization just computed and for one a plan already
    holds: both decide which store gets which price.
    """

    if (
        not isinstance(optimization, dict)
        or not _nonempty_str(plan_id)
        or optimization.get("plan_id") != plan_id
        or _parse_aware_datetime(optimization.get("optimized_at")) is None
        or not _priceops_items_valid(plan_items)
    ):
        return False
    rows = optimization.get("items")
    if (
        not isinstance(rows, list)
        or not all(isinstance(row, dict) for row in rows)
        or [(row.get("item_id"), row.get("store_id")) for row in rows]
        != [(item["item_id"], item["store_id"]) for item in plan_items]
    ):
        return False
    metadata = _as_dict(optimization.get("solver_metadata"))
    return (
        _finite_numbers(optimization, "total_incremental_gross_margin")
        and type(optimization.get("hard_constraint_violation_count")) is int
        and optimization["hard_constraint_violation_count"] == 0
        and optimization.get("is_constraint_safe") is True
        and optimization.get("is_feasible") is True
        and optimization.get("solver_status") == "optimal"
        and optimization.get("solver_version") == PRICEOPS_PRODUCTION_SOLVER_VERSION
        and metadata.get("mode") == PRICEOPS_PRODUCTION_EXECUTION_MODE
        # The solver must have read the snapshots this plan's items cite.
        and metadata.get("source_snapshot_ids")
        == sorted({snap for item in plan_items for snap in item["source_snapshot_ids"]})
        and all(
            _finite_numbers(
                row, "current_price", "recommended_price", "incremental_gross_margin"
            )
            and row.get("infeasible") is False
            and row.get("solver_version") == PRICEOPS_PRODUCTION_SOLVER_VERSION
            # Activation reprices exactly the rows flagged as changed.
            and row.get("price_changed")
            is (abs(row["recommended_price"] - row["current_price"]) > 1e-9)
            for row in rows
        )
    )


def priceops_held_optimization_ok(
    before_state: Mapping[str, Any], *, action: Any, decision: Any, plan_id: Any
) -> bool:
    """Submit, approve and activate all move the optimization the plan holds.

    It must be the one stored by the plan's latest move to ``optimized``. A
    rejection stops the plan, and simulate/optimize compute a new result.
    """

    if action not in {"submit", "approve", "activate"} or (
        action == "approve" and _priceops_decision(decision) == "rejected"
    ):
        return True
    optimization = before_state.get("optimization")
    if not priceops_optimization_valid(
        optimization, plan_id=plan_id, plan_items=before_state.get("items")
    ):
        return False
    history = before_state.get("status_history")
    moves = [
        row
        for row in (history if isinstance(history, list) else [])
        if isinstance(row, dict) and row.get("to_status") == "optimized"
    ]
    moved_at = _parse_aware_datetime(moves[-1].get("occurred_at")) if moves else None
    return moved_at is not None and moved_at == _parse_aware_datetime(
        optimization["optimized_at"]
    )


def priceops_result_record_valid(
    result: Any,
    *,
    action: Any,
    before_state: Mapping[str, Any],
    plan_id: Any,
    expected_actor: Any,
    correlation_id: Any,
) -> bool:
    """One new, complete result of ``action`` for this plan's own items.

    A result's rows are not the plan's inputs: they carry what was computed for
    each ``(item_id, store_id)``. ``activate`` rows are the price changes of the
    optimization the plan already held.
    """

    if not isinstance(action, str) or action not in PRICEOPS_RESULTS:
        return False
    stored_key, time_key = PRICEOPS_RESULTS[action]
    plan_items = before_state.get("items")
    prior = before_state.get(stored_key)
    if (
        not isinstance(result, dict)
        or not _nonempty_str(plan_id)
        or result.get("plan_id") != plan_id
        or result == prior
        or _parse_aware_datetime(result.get(time_key)) is None
        or not _priceops_items_valid(plan_items)
    ):
        return False
    rows = result.get("treatments" if action == "activate" else "items")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    if action == "optimize":
        return priceops_optimization_valid(result, plan_id=plan_id, plan_items=plan_items)
    if action == "activate":
        optimization = before_state.get("optimization")
        return (
            priceops_optimization_valid(optimization, plan_id=plan_id, plan_items=plan_items)
            and _nonempty_str(result.get("execution_id"))
            and result["execution_id"] != _as_dict(prior).get("execution_id")
            and result.get("status") == "succeeded"
            and _canonical_uuid(expected_actor) is not None
            and result.get("executor") == _canonical_uuid(expected_actor)
            and _nonempty_str(correlation_id)
            and result.get("correlation_id") == correlation_id
            and [
                (
                    row.get("item_id"),
                    row.get("store_id"),
                    row.get("from_price"),
                    row.get("to_price"),
                    row.get("expected_incremental_gross_margin"),
                )
                for row in rows
            ]
            == [
                (
                    item.get("item_id"),
                    item.get("store_id"),
                    item.get("current_price"),
                    item.get("recommended_price"),
                    item.get("incremental_gross_margin"),
                )
                for item in optimization["items"]
                if item["price_changed"] is True
            ]
        )
    if [(row.get("item_id"), row.get("store_id")) for row in rows] != [
        (item["item_id"], item["store_id"]) for item in plan_items
    ]:
        return False
    return _finite_numbers(result, "expected_gross_margin") and all(
        _finite_numbers(row, "price", "unit_cost", "expected_gross_margin")
        and all(
            _finite_numbers(_as_dict(row.get(band)), "p10", "p50", "p90")
            for band in ("demand", "revenue", "gross_margin")
        )
        for row in rows
    )


def priceops_result_valid(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    *,
    action: Any,
    plan_id: Any,
    expected_actor: Any,
    correlation_id: Any,
    written_result: Any,
) -> bool:
    """The plan GET stores exactly the replied result; other results stand."""

    target = PRICEOPS_RESULTS.get(action) if isinstance(action, str) else None
    if any(
        not _same_json(after_state.get(stored), before_state.get(stored))
        for stored, _ in PRICEOPS_RESULTS.values()
        if target is None or stored != target[0]
    ):
        return False
    if target is None:
        return written_result is None
    history = after_state.get("status_history")
    moved = _as_dict(history[-1]) if isinstance(history, list) and history else {}
    moved_at = _parse_aware_datetime(moved.get("occurred_at"))
    return (
        priceops_result_record_valid(
            written_result,
            action=action,
            before_state=before_state,
            plan_id=plan_id,
            expected_actor=expected_actor,
            correlation_id=correlation_id,
        )
        and _same_json(after_state.get(target[0]), written_result)
        # The service stores the result and its status move at one instant.
        and moved_at is not None
        and moved_at == _parse_aware_datetime(written_result[target[1]])
    )


INTAKE_DECISION_STAGES: Mapping[str, str] = {
    "create": "READY",
    "revise": "READY",
    "duplicate": "READY",
    "quarantine": "QUARANTINED",
    "reject": "FAILED",
}


def intake_decision_admissible(
    state: Mapping[str, Any], action: Any, scoped_target_listing_id: Any
) -> bool:
    """Whether ``decide_intake`` may act on this state, checked before the write."""

    target = state.get("matchResult.targetListingId")
    if not isinstance(action, str) or action not in INTAKE_DECISION_STAGES:
        return False
    if target is not None and not _nonempty_str(target):
        return False
    if action in {"revise", "duplicate"} and not _nonempty_str(scoped_target_listing_id):
        return False
    # A merge confirms the match held before it, never a fresh one.
    return action != "duplicate" or target == scoped_target_listing_id


def intake_match_after(
    action: str, before: Mapping[str, Any], target_listing_id: Any
) -> dict[str, Any]:
    """The match ``decide_intake`` leaves behind, without its free-text summary.

    Only ``create`` and ``revise`` may name another listing, and a measurement
    of the old match is dropped with it. The other actions keep the target.
    """

    held = {key: before.get(key) for key in INTAKE_MATCH_FIELDS}
    held.update({key: before.get(key) for key in INTAKE_MATCH_SIGNALS})
    unmatched = all(held[key] is None for key in INTAKE_MATCH_FIELDS)
    retargeted = {
        "targetListingId": target_listing_id,
        "confidence": None,
        **dict.fromkeys(INTAKE_MATCH_SIGNALS, []),
    }
    if action == "create":
        held.update(retargeted, outcome="NEW", outcomeLabel="新物件")
    elif action == "revise" and unmatched:
        held["targetListingId"] = target_listing_id
    elif action == "revise" and held["targetListingId"] != target_listing_id:
        held.update(retargeted)
    elif action in {"quarantine", "reject"} and unmatched:
        held.update(retargeted, targetListingId=None, confidence=0.0,
                    outcome="QUARANTINED", outcomeLabel="已隔離")
    elif action == "quarantine":
        held["outcome"] = "QUARANTINED"
    return held


def _intake_match_same(
    served: Mapping[str, Any], expected: Mapping[str, Any], keys: Collection[str]
) -> bool:
    return all(
        _same_json(served.get(key), expected[key])
        # 0 and 0.0 are one confidence; ``false`` is none.
        or (key == "confidence" and _measure_equal(served.get(key), expected[key]))
        for key in keys
    )


def intake_decision_outcome_valid(
    *,
    action: Any,
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    scoped_target_listing_id: Any,
) -> bool:
    """One decision, as ``decide_intake`` persists it, between two served states.

    The states are the spec's ``state_paths``, so the runner (before it reports
    the readback) and the receipt verifier ask exactly the same question.
    """

    if not intake_decision_admissible(before_state, action, scoped_target_listing_id):
        return False
    before_version, after_version = before_state.get("version"), after_state.get("version")
    prior, trail = before_state.get("auditEvents"), after_state.get("auditEvents")
    target = after_state.get("matchResult.targetListingId")
    stage = INTAKE_DECISION_STAGES[action]
    if (
        type(before_version) is not int
        or before_version < 1
        or type(after_version) is not int
        or after_version != before_version + 1
        or not allowed_value_served(before_state.get("stage"), INTAKE_STAGES)
        or after_state.get("stage") != stage
        # A decision never rewrites where the intake came from.
        or not all(
            _same_json(before_state.get(key), after_state.get(key))
            for key in ("sourceId", "policy", "intakeMethod", "snapshotId")
        )
        # It appends its own audit row to the trail and touches no other.
        or not isinstance(prior, list)
        or not isinstance(trail, list)
        or len(trail) != len(prior) + 1
        or not _same_json(trail[:-1], prior)
    ):
        return False
    if action in {"create", "revise", "duplicate"} and not _nonempty_str(target):
        return False
    before_match, after_match = (
        {key: state.get(f"matchResult.{key}") for key in INTAKE_MATCH_FIELDS}
        for state in (before_state, after_state)
    )
    if (
        (action == "create" and before_match["targetListingId"] == target)
        or (action in {"revise", "duplicate"} and target != scoped_target_listing_id)
        or not _intake_match_same(
            after_match, intake_match_after(action, before_match, target), INTAKE_MATCH_FIELDS
        )
    ):
        return False
    metadata = _as_dict(_as_dict(trail[-1]).get("metadata"))
    changes = _as_dict(metadata.get("beforeAfter"))
    if (
        metadata.get("decision") != action
        or metadata.get("stage") != stage
        or "targetListingId" not in metadata
        or metadata["targetListingId"] != target
        or not _same_json(
            changes.get("stage"), {"before": before_state.get("stage"), "after": stage}
        )
    ):
        return False
    if "matchResult" in changes:
        # ``mask_intake`` withholds this history from every HTTP reply, so its
        # absence is not a gap. A copy that is there may not say anything else.
        copied = _as_dict(changes["matchResult"])
        if set(copied) != {"before", "after"} or not all(
            _intake_match_same(_as_dict(copied[side]), match, INTAKE_MATCH_FIELDS)
            for side, match in (("before", before_match), ("after", after_match))
        ):
            return False
    if action == "create":
        listed = _as_dict(changes.get("listings_count"))
        count = listed.get("before")
        return (
            type(count) is int
            and count >= 0
            and _same_json(listed, {"before": count, "after": count + 1})
        )
    return True


def _measure_equal(left: Any, right: Any) -> bool:
    """Equal facts across JSON/SQL number and numeric-string representations."""

    if isinstance(left, bool) or isinstance(right, bool):
        return False
    if left == right:
        return True
    try:
        return float(left) == float(right)
    except (OverflowError, TypeError, ValueError):
        return False


def _optional_fact(value: Any) -> bool:
    """A listing fact as served: text, a finite number, or absent."""

    return value is None or isinstance(value, str) or _finite_numbers({"fact": value}, "fact")


def _finite_float(value: Any) -> bool:
    """Whether ``value`` converts to a finite float (as ``_dict_to_listing`` converts)."""

    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _malformed_masks(row: Mapping[str, Any]) -> set[str]:
    """Fields of ``row`` whose mask flag is no boolean, or withholds nothing."""

    return {
        key.removesuffix("_masked")
        for key, flag in row.items()
        if key.endswith("_masked")
        and (type(flag) is not bool or (flag and row.get(key.removesuffix("_masked")) is not None))
    }


def intake_malformed_fields(intake: Mapping[str, Any], action: Any) -> list[str]:
    """Intake fields (names only) that are not shaped as the owner keeps them.

    Every decision reads the whole field table and appends to the audit trail,
    so one cell or row that is no object stops any action; it is not a field
    the intake does not have. ``create`` also reads ``originalUrl`` itself,
    which may be null but not missing.
    """

    cells = intake.get("parsedFields")
    malformed = {
        name
        for name in ("originalUrl", "heatZoneId", "snapshotId")
        if intake.get(name) is not None and not isinstance(intake[name], str)
    }
    malformed |= _malformed_masks(intake)
    if action == "create" and "originalUrl" not in intake:
        malformed.add("originalUrl")
    if not _object_rows(intake.get("auditEvents")):
        malformed.add("auditEvents")
    if not isinstance(cells, dict):
        malformed.add("parsedFields")
    else:
        malformed |= {
            f"parsedFields.{name}"
            for name, cell in cells.items()
            if not isinstance(cell, dict) or type(cell.get("masked", False)) is not bool
        }
    return sorted(malformed)


def intake_effective_fields(parsed_fields: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The owner's ``effective_fields``: a correction wins over the parsed value.

    Pinned, not imported: a release gate must not run the code it judges. The
    anti-drift suite binds the two. Like the owner's it takes well-formed cells
    only, see ``intake_malformed_fields``.
    """

    return {
        name: cell.get("normalizedValue")
        if cell.get("correctedValue") in (None, "")
        else cell["correctedValue"]
        for name, cell in parsed_fields.items()
    }


def intake_effective_facts(parsed_fields: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The effective fields a decision copies into its listing, by listing name."""

    values = intake_effective_fields(parsed_fields)
    return {name: values[key] for name, key in INTAKE_FACT_FIELDS.items() if key in values}


def intake_unusable_fields(
    action: Any, parsed_fields: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """Submitted fields ``decide_intake`` would copy that it, or this run, cannot use.

    ``create`` needs the owner's required fields; ``revise`` takes the ones the
    intake has. A masked value cannot be compared with the listing it is written
    to. The other actions copy no field.
    """

    if action not in ("create", "revise"):
        return []
    values = intake_effective_fields(parsed_fields)
    copied = [*INTAKE_FACT_FIELDS.values()]
    if action == "create":
        copied += ["address", "providerListingId"]
    unusable = {
        name
        for name in copied
        if name in parsed_fields
        and (
            parsed_fields[name].get("masked", False) is not False
            # What the owner leaves out when absent must be text, or a number.
            or (name not in INTAKE_REQUIRED_FIELDS and not _optional_fact(values[name]))
        )
    }
    for name in INTAKE_REQUIRED_FIELDS:
        value = values.get(name)
        if name == "address":
            usable = action == "revise" or _nonempty_str(value)
        elif action == "revise" and name not in values:
            usable = True
        else:
            try:
                number = math.nan if isinstance(value, bool) else float(value)
            except (OverflowError, TypeError, ValueError):
                number = math.nan
            usable = math.isfinite(number) and (number > 0 or action == "revise")
        if not usable:
            unusable.add(name)
    return sorted(unusable)


def intake_malformed_target(action: Any, listing: Mapping[str, Any]) -> list[str]:
    """Fields (names only) of the target listing this decision cannot work on.

    Both ``revise`` and ``duplicate`` persist the target through
    ``_sync_listing_to_repo -> _dict_to_listing``, which reads ``status``,
    ``floor``, and ``float(...)`` of ``rentPerMonth`` and ``areaPing``.
    """

    malformed = set(_malformed_masks(listing))
    if not _nonempty_str(listing.get("status")):
        malformed.add("status")
    for name in ("rentPerMonth", "areaPing"):
        if name not in listing or not _finite_float(listing[name]):
            malformed.add(name)
    if "floor" not in listing or not _optional_fact(listing["floor"]):
        malformed.add("floor")
    for name in ("address", "sourceUrl", "sourceListingId", "heatZoneId", "snapshotId", "sourceId"):
        if listing.get(name) is not None and not isinstance(listing[name], str):
            malformed.add(name)
    return sorted(malformed)


def intake_submission_changes(before: Any, served: Any) -> list[str]:
    """Names (never values) of submission fields that differ between two replies."""

    old, new = _as_dict(before), _as_dict(served)
    return sorted(
        name
        for name in (old.keys() | new.keys()) - INTAKE_DECISION_FIELDS
        if (name in old) != (name in new) or not _same_json(old.get(name), new.get(name))
    )


def intake_listing_source(
    action: Any, intake: Mapping[str, Any], prior_listing: Any
) -> dict[str, Any]:
    """Where the decided listing is and came from, as the owner leaves it.

    ``create`` copies it from the intake; no decision edits it on an existing
    listing. Compared in the run only: addresses stay out of the receipt.
    """

    if action != "create":
        held = _as_dict(prior_listing)
        return {
            key: held.get(key, False if key.endswith("_masked") else None)
            for key in INTAKE_LISTING_SOURCE_FIELDS
        }
    values = intake_effective_fields(intake["parsedFields"])
    return {
        "address": values.get("address"),
        "sourceUrl": intake.get("originalUrl"),
        "sourceUrl_masked": intake.get("originalUrl_masked", False),
        "sourceListingId": values.get("providerListingId") or "",
        "heatZoneId": intake.get("heatZoneId"),
    }


def intake_listing_source_kept(listing: Mapping[str, Any], source: Mapping[str, Any]) -> bool:
    """Whether a served listing is where, and from where, ``source`` says.

    A mask flag is a boolean, and one that is not there withholds nothing.
    """

    return all(
        listing.get(key, False) is value
        if key.endswith("_masked")
        else _same_json(_blank_to_none(listing.get(key)), _blank_to_none(value))
        for key, value in source.items()
    )


def intake_target_listing_valid(
    *,
    action: Any,
    before_listing: Any,
    after_listing: Any,
    target_listing_id: Any,
    tenant_id: Any,
    source_id: Any,
    snapshot_id: Any,
    intake_facts: Any,
    audit_metadata: Mapping[str, Any],
) -> bool:
    """The decision's durable listing, as ``decide_intake`` writes it.

    ``create`` stores the intake's source, its snapshot (a manual entry may have
    none) and its facts as a ``new`` listing. ``revise`` and ``duplicate``
    append the intake's own ``snapshotId`` to the target's existing
    ``sourceEvidence`` and put it on watch; there is no other marker.
    """

    snapshot_id = _blank_to_none(snapshot_id)
    if (
        not isinstance(after_listing, dict)
        or set(after_listing) != set(INTAKE_TARGET_FIELDS)
        or find_surrogate_values([before_listing, after_listing])
        or not _nonempty_str(target_listing_id)
        or after_listing.get("id") != target_listing_id
        or _canonical_uuid(tenant_id) is None
        or _canonical_uuid(after_listing.get("tenantId")) != _canonical_uuid(tenant_id)
        or (snapshot_id is not None and not _nonempty_str(snapshot_id))
        or not isinstance(intake_facts, dict)
        or not all(
            _optional_fact(facts.get(name))
            for facts in (after_listing, intake_facts)
            for name in INTAKE_FACT_FIELDS
        )
    ):
        return False
    evidence = after_listing.get("sourceEvidence")
    if action == "create":
        return (
            before_listing is None
            and _nonempty_str(source_id)
            and after_listing.get("sourceId") == source_id
            and evidence == ([snapshot_id] if snapshot_id else [])
            and _blank_to_none(after_listing.get("snapshotId")) == snapshot_id
            and after_listing.get("status") == "new"
            and _finite_numbers(after_listing, "rentPerMonth", "areaPing")
            and all(
                after_listing[name] > 0
                and _measure_equal(after_listing[name], intake_facts.get(name))
                for name in ("rentPerMonth", "areaPing")
            )
            and _measure_equal(
                "" if after_listing["floor"] is None else after_listing["floor"],
                # The owner writes ``floor or ""``.
                intake_facts.get("floor") or "",
            )
        )
    if action not in {"revise", "duplicate"} or not isinstance(before_listing, dict):
        return False
    prior = before_listing.get("sourceEvidence")
    if (
        before_listing.get("id") != target_listing_id
        or _canonical_uuid(before_listing.get("tenantId")) != _canonical_uuid(tenant_id)
        or after_listing.get("sourceId") != before_listing.get("sourceId")
        or after_listing.get("snapshotId") != before_listing.get("snapshotId")
        or not isinstance(prior, list)
        or not all(_nonempty_str(item) for item in prior)
        or not snapshot_id
        or snapshot_id in prior
        or evidence != [*dict.fromkeys(prior), snapshot_id]
        or after_listing.get("status") != "watching"
    ):
        return False
    changes = _as_dict(audit_metadata.get("beforeAfter"))
    if action == "duplicate":
        # A merge only adds evidence; the target's own facts stay as they were.
        return (
            all(
                _finite_float(before_listing.get(name)) and _finite_float(after_listing.get(name))
                for name in ("rentPerMonth", "areaPing")
            )
            and _same_json(
                changes.get("target_evidence_count"),
                {"before": len(prior), "after": len(evidence)},
            )
            and all(
                _measure_equal(after_listing.get(name), before_listing.get(name))
                for name in INTAKE_FACT_FIELDS
            )
        )
    return all(
        _finite_float(before_listing.get(name)) and _finite_float(after_listing.get(name))
        for name in ("rentPerMonth", "areaPing")
    ) and all(
        {"before", "after"} <= set(_as_dict(changes.get(change)))
        and _measure_equal(changes[change]["before"], before_listing.get(name))
        and _measure_equal(changes[change]["after"], after_listing.get(name))
        # A fact the intake does not carry leaves the target's own in place.
        and _measure_equal(after_listing.get(name), intake_facts.get(name, before_listing.get(name)))
        for change, name in (
            ("target_rent", "rentPerMonth"),
            ("target_area", "areaPing"),
            ("target_floor", "floor"),
        )
    )


def native_policy_trail_valid(
    trail: Any,
    *,
    submission: Mapping[str, Any],
    submitter_id: Any,
    recorded_policy_state: Any = None,
) -> bool:
    """Every native transition from admission to quarantine, step by step."""

    allowed_reasons = NATIVE_POLICY_QUARANTINE_REASON_CODES.get(recorded_policy_state)
    outbox_event_id = _canonical_uuid(submission.get("outbox_event_id"))
    audit_event_id = _canonical_uuid(submission.get("audit_event_id"))
    if (
        not allowed_reasons
        or outbox_event_id is None
        or audit_event_id is None
        or not isinstance(trail, list)
        or len(trail) != len(NATIVE_POLICY_QUARANTINE_TRAIL)
        or not all(isinstance(item, dict) for item in trail)
        or _canonical_uuid(submitter_id) is None
    ):
        return False
    correlation_id = submission.get("correlation_id")
    transition_ids = [_canonical_uuid(item.get("transition_id")) for item in trail]
    job_ids = [_canonical_uuid(item.get("job_id")) for item in trail[1:]]
    causation_ids = [_canonical_uuid(item.get("causation_id")) for item in trail[1:]]
    if (
        _canonical_uuid(correlation_id) is None
        or None in transition_ids
        or len(set(transition_ids)) != len(trail)
        or trail[0].get("transition_id") != submission.get("transition_id")
        or trail[0].get("job_id") is not None
        or trail[0].get("causation_id") is not None
        or None in job_ids
        or len(set(job_ids)) != len(job_ids)
        or None in causation_ids
        or len(set(causation_ids)) != len(causation_ids)
        or causation_ids[0] != outbox_event_id
        or audit_event_id in set(causation_ids)
    ):
        return False
    for version, (item, native) in enumerate(
        zip(trail, NATIVE_POLICY_QUARANTINE_TRAIL, strict=True), 1
    ):
        from_state, to_state, principal, permission, records_policy = native
        expected_version = item.get("expected_version")
        policy_version = item.get("source_policy_version")
        reason_code = item.get("reason_code")
        reason_ok = (
            isinstance(reason_code, str) and reason_code in allowed_reasons
            if version == len(NATIVE_POLICY_QUARANTINE_TRAIL)
            else reason_code is None
        )
        if (
            item.get("from_state") != from_state
            or item.get("to_state") != to_state
            or item.get("service_principal") != principal
            or item.get("actor_subject_id") != (submitter_id if principal is None else None)
            or item.get("permission") != permission
            or not reason_ok
            or type(item.get("sequence_no")) is not int
            or type(item.get("resulting_version")) is not int
            or not item["sequence_no"] == item["resulting_version"] == version
            or (
                expected_version is not None
                if version == 1
                else type(expected_version) is not int or expected_version != version - 1
            )
            or (
                type(policy_version) is not int or policy_version < 1
                if records_policy
                else policy_version is not None
            )
            or item.get("correlation_id") != correlation_id
            or item.get("source_snapshot_id") is not None
            or item.get("match_case_id") is not None
        ):
            return False
    return True


def _canonical_uuid(value: Any) -> str | None:
    if not isinstance(value, (str, UUID)):
        return None
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def audit_identities(entry: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """Every request correlation and audit event id this journey's evidence rests on.

    An id belongs to the log that serves it: all journeys share the platform
    audit log, and a record's own durable trail belongs to its journey.
    """

    captured = _as_dict(entry.get("captured"))
    reads = list(_as_dict(_as_dict(entry.get("actor")).get("verified_grants")).values())
    if "approver_readback" in captured:
        reads.append(_as_dict(captured["approver_readback"]).get("served_decision"))
    if "exporter_readback" in captured:
        reads.append(_as_dict(captured["exporter_readback"]).get("served_decision"))
    raw_refs = entry.get("audit_refs")
    refs = [_as_dict(ref) for ref in raw_refs] if isinstance(raw_refs, list) else []
    policy = _as_dict(entry.get("policy_outcome"))
    native = _as_dict(policy.get("submission")).get("correlation_id")
    extra_gov_correlations: list[Any] = []
    if "exporter_read" in captured:
        exp_read = _as_dict(captured["exporter_read"])
        extra_gov_correlations.extend(
            exp_read.get(k)
            for k in (
                "sources_correlation_id",
                "ledger_correlation_id",
                "operator_packages_correlation_id",
            )
        )
    if "foreign_exporter_read" in captured:
        fexp_read = _as_dict(captured["foreign_exporter_read"])
        extra_gov_correlations.extend(
            fexp_read.get(k)
            for k in (
                "sources_correlation_id",
                "ledger_correlation_id",
                "operator_packages_correlation_id",
            )
        )
    if "decision_role_export_denied" in captured:
        extra_gov_correlations.append(
            _as_dict(captured["decision_role_export_denied"]).get(
                "exporter_operator_packages_correlation_id"
            )
        )
    if "cross_tenant_export_denied" in captured:
        cross_refusal = _as_dict(captured["cross_tenant_export_denied"])
        extra_gov_correlations.extend(
            cross_refusal.get(k)
            for k in (
                "exporter_operator_packages_correlation_id",
                "foreign_operator_packages_correlation_id",
            )
        )
    if "exporter_readback" in captured:
        exp_rb = _as_dict(captured["exporter_readback"])
        extra_gov_correlations.extend(
            exp_rb.get(k)
            for k in (
                "operator_packages_correlation_id",
                "foreign_exports_correlation_id",
                "foreign_operator_packages_correlation_id",
            )
        )
    correlations = [
        *(_as_dict(read).get("correlation_id") for read in reads),
        *_as_dict(entry.get("correlation_ids")).values(),
        *extra_gov_correlations,
        # The first owner read is already here as the foreign reader's grant.
        *(
            _as_dict(_as_dict(captured["cross_tenant_issue"]).get(name)).get("correlation_id")
            for name in ("refusal", "owner_reread")
            if "cross_tenant_issue" in captured
        ),
        # The canonical intake may record its event under its own correlation.
        *([native] if _present(native) and native != policy.get("correlation_id") else []),
    ]
    return [
        *(("correlation", value) for value in correlations),
        *(("platform", _as_dict(read).get("event_id")) for read in reads),
        *(("platform", ref.get("authorization_event_id")) for ref in refs),
        *(
            ("platform", proof.get("authorization_event_id"))
            for proof in (
                _as_dict(captured.get("decision_role_export_denied")).get("canonical"),
                _as_dict(captured.get("decision_role_export_denied")).get("legacy"),
                captured.get("cross_tenant_export_denied"),
            )
            if isinstance(proof, Mapping) and "authorization_event_id" in proof
        ),
        *(
            (
                "platform" if ref.get("source") == "platform" else f"{entry.get('journey')}:durable",
                ref.get("event_id"),
            )
            for ref in refs
        ),
    ]


def identities_distinct(
    identities: Sequence[tuple[str, Any]], earlier: Collection[tuple[str, str]] = ()
) -> bool:
    """One audit event, or one correlation, never proves two requests."""

    if not all(_nonempty_str(value) for _, value in identities):
        return False
    stripped = {(log, value.strip()) for log, value in identities}
    return len(stripped) == len(identities) and stripped.isdisjoint(earlier)


def used_identities(identities: Sequence[tuple[str, Any]]) -> set[tuple[str, str]]:
    return {(log, value.strip()) for log, value in identities if _nonempty_str(value)}


def _redactor(*secret_values: str) -> Callable[[Any], str]:
    secrets = sorted({value for value in secret_values if value}, key=len, reverse=True)

    def redact(value: Any) -> str:
        text = str(value)
        for secret in secrets:
            text = text.replace(secret, "<redacted>")
        return re.sub(
            r"\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", text, flags=re.IGNORECASE
        )

    return redact


def _failure_detail(response: Response, *, expected: str = "") -> str:
    if response.failed:
        return response.error
    parts = [f"status={response.status}"]
    if expected:
        parts.append(f"(expected {expected})")
    return " ".join(parts)


def _cookie_header(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in sorted(cookies.items()) if value)


_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_.]+)\}")


def render(template: str, variables: Mapping[str, Any], *, quote: bool) -> str:
    """Substitute ``{a.b}`` placeholders; a missing variable raises KeyError."""

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        value = dig(variables, key)
        if not _present(value) or isinstance(value, (dict, list)):
            raise KeyError(key)
        return urllib.parse.quote(str(value), safe="") if quote else str(value)

    return _PLACEHOLDER.sub(substitute, template)


# ---------------------------------------------------------------------------
# Immutable release binding
# ---------------------------------------------------------------------------


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Mirror of ``release_manifest.compute_manifest_digest``.

    Pinned rather than imported so the acceptance program never trusts code
    from the artefact it judges; the anti-drift suite binds the two.
    """

    payload = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sealed_release_profile(manifest: Mapping[str, Any]) -> str:
    """Mirror of ``release_manifest.manifest_release_profile``."""

    if manifest.get("release_profile") is None:
        return RELEASE_PROFILE_FULL
    profile = manifest["release_profile"]
    return str(profile.get("name") or "") if isinstance(profile, dict) else ""


@dataclass(frozen=True)
class ReleaseBinding:
    release_sha: str
    manifest_digest: str
    profile: str
    caller_profile: str
    errors: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def full_admitted(self) -> bool:
        return self.valid and self.profile == RELEASE_PROFILE_FULL

    def execution_admitted(self, evidence_class: str) -> bool:
        """May this class of run execute? For SIMULATED this is never acceptance."""
        if evidence_class == EVIDENCE_SIMULATED:
            return self.valid and self.profile == RELEASE_PROFILE_DEV_ADMIN
        return self.full_admitted

    @property
    def caller_override_refused(self) -> bool:
        return bool(self.caller_profile) and self.caller_profile != self.profile

    def as_dict(self) -> dict[str, Any]:
        return {
            "release_sha": self.release_sha,
            "manifest_digest": self.manifest_digest,
            "sealed_release_profile": self.profile,
            "caller_release_profile": self.caller_profile or None,
            "caller_profile_override_refused": self.caller_override_refused,
            "full_profile_admitted": self.full_admitted,
            "errors": list(self.errors),
        }


def bind_release(
    manifest: Mapping[str, Any] | None,
    *,
    expected_sha: str,
    expected_digest: str,
    caller_profile: str = "",
    load_error: str = "",
) -> ReleaseBinding:
    """Bind the run to the sealed manifest; the caller's profile never wins."""

    errors: list[str] = []
    expected_sha = expected_sha.strip().lower()
    expected_digest = expected_digest.strip().lower()
    caller = caller_profile.strip().lower()
    if not SHA_PATTERN.fullmatch(expected_sha):
        errors.append("missing/invalid 40-hex expected release SHA")
    if not DIGEST_PATTERN.fullmatch(expected_digest):
        errors.append(f"missing/invalid expected manifest digest ({MANIFEST_DIGEST_ENV})")
    if load_error:
        errors.append(load_error)
    if not isinstance(manifest, Mapping):
        if not load_error:
            errors.append(f"no immutable release manifest was provided ({RELEASE_MANIFEST_ENV})")
        return ReleaseBinding(expected_sha, "", "", caller, tuple(errors))

    computed = compute_manifest_digest(manifest)
    if str(manifest.get("manifest_digest") or "") != computed:
        errors.append("manifest_digest does not match the manifest's canonical payload")
    if DIGEST_PATTERN.fullmatch(expected_digest) and computed != expected_digest:
        errors.append("manifest digest differs from the deployed release's admitted digest")
    candidate = str(manifest.get("candidate_sha") or "").strip().lower()
    if candidate != expected_sha:
        errors.append(
            f"manifest candidate_sha={candidate or '<missing>'} is not the expected release SHA"
        )
    profile = sealed_release_profile(manifest)
    if profile not in KNOWN_RELEASE_PROFILES:
        errors.append(f"manifest seals an unknown release profile {profile!r}")
    return ReleaseBinding(expected_sha, computed, profile, caller, tuple(errors))


def load_json_file(path: Path | None, *, label: str) -> tuple[dict[str, Any] | None, str]:
    if path is None:
        return None, ""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"{label} cannot be read: {type(exc).__name__}"
    if not isinstance(payload, dict):
        return None, f"{label} is not a JSON object"
    return payload, ""


# ---------------------------------------------------------------------------
# Scope authorization
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JourneyScope:
    journey_id: str
    tenant_id: str
    actors: Mapping[str, str]
    account_ids: Mapping[str, str]
    records: Mapping[str, str]
    foreign_tenant_id: str
    foreign: Mapping[str, str]
    writes: Mapping[str, Mapping[str, Any]]
    approval_ref: str = ""

    def as_receipt(self) -> dict[str, Any]:
        price_act = str(_as_dict(self.writes.get("price_action")).get("action") or "")
        price_body = _as_dict(_as_dict(self.writes.get("price_action")).get("body"))
        adlift_reason = _as_dict(_as_dict(self.writes.get("adlift_job")).get("body")).get("reason")
        adlift_campaigns = _as_dict(_as_dict(self.writes.get("adlift_job")).get("body")).get("campaigns")
        adlift_campaign = (
            _as_dict(adlift_campaigns[0])
            if isinstance(adlift_campaigns, list)
            and adlift_campaigns
            and isinstance(adlift_campaigns[0], Mapping)
            else {}
        )
        solve_reason = _as_dict(_as_dict(self.writes.get("solve")).get("body")).get("reason")
        return {
            "tenant_id": self.tenant_id,
            "actors": dict(self.actors),
            "account_ids": dict(self.account_ids),
            "records": dict(self.records),
            "foreign_tenant_id": self.foreign_tenant_id,
            "foreign_records": dict(self.foreign),
            "authorized_actions": {
                key: str(_as_dict(value).get("action") or "") for key, value in self.writes.items()
            },
            "approval_ref": self.approval_ref or None,
            "authorized_outcomes": {
                "report_content_digest": outcome_content_digest({
                    key: _as_dict(_as_dict(self.writes.get("report")).get("body")).get(key)
                    for key in ("category", "message")
                }) if self.journey_id == "franchise" else None,
                "report_reason_digest": outcome_content_digest({
                    "reason": str(_as_dict(_as_dict(self.writes.get("report")).get("body")).get("message") or "").strip()
                }) if self.journey_id == "franchise" else None,
                "solve_reason_digest": (
                    outcome_content_digest({"reason": solve_reason.strip()})
                    if self.journey_id == "expansion"
                    and isinstance(solve_reason, str)
                    and solve_reason.strip()
                    else None
                ),
                "submit_reason_digest": outcome_content_digest({
                    "reason": _netplan_submit_reason(self.writes)
                }) if self.journey_id == "expansion" else None,
                "approval_reason_digest": outcome_content_digest({
                    "reason": _as_dict(_as_dict(self.writes.get("decide")).get("body")).get("reason")
                }) if self.journey_id == "expansion" else None,
                "governance": {
                    **governance_outcome(str(_as_dict(self.writes.get("decision")).get("action")), _as_dict(_as_dict(self.writes.get("decision")).get("body"))),
                    "audit_reason": str(_as_dict(_as_dict(self.writes.get("decision")).get("body")).get("reason") or "").strip(),
                } if self.journey_id == "governance" else None,
                "governance_export": (
                    governance_export_outcome(
                        _as_dict(_as_dict(self.writes.get("export_evidence_package")).get("body")),
                        decision_id=self.records.get("evidence_decision_id"),
                    )
                    if self.journey_id == "governance"
                    else None
                ),
                "transition_body": dict(_as_dict(_as_dict(self.writes.get("transition")).get("body")))
                if self.journey_id == "operations" else None,
                "price_action_reason": (
                    (
                        price_body["reason"].strip()
                        if isinstance(price_body.get("reason"), str) and price_body["reason"].strip()
                        else PRICEOPS_DEFAULT_REASONS.get(price_act)
                    )
                    or None
                ) if self.journey_id == "growth" else None,
                "adlift_job_reason_digest": (
                    outcome_content_digest({"reason": adlift_reason.strip()})
                    if self.journey_id == "growth"
                    and isinstance(adlift_reason, str)
                    and adlift_reason.strip()
                    else None
                ),
                "adlift_campaign": {
                    "campaign_id": adlift_campaign.get("campaign_id"),
                    "campaign_configuration_revision": adlift_campaign.get("campaign_configuration_revision"),
                    "declared_data_version": (
                        adlift_campaign["declared_data_version"].strip()
                        if _nonempty_str(adlift_campaign.get("declared_data_version"))
                        else None
                    ),
                    "source_snapshot_ids": _nonempty_string_list(adlift_campaign.get("source_snapshot_ids")),
                    "treatment_store_ids": _nonempty_string_list(adlift_campaign.get("treatment_store_ids")),
                    "candidate_control_store_ids": _nonempty_string_list(
                        adlift_campaign.get("candidate_control_store_ids")
                    ),
                    "pre_period_start": (
                        adlift_campaign["pre_period_start"].strip()
                        if _nonempty_str(adlift_campaign.get("pre_period_start"))
                        else None
                    ),
                    "pre_period_end": (
                        adlift_campaign["pre_period_end"].strip()
                        if _nonempty_str(adlift_campaign.get("pre_period_end"))
                        else None
                    ),
                    "campaign_period_start": (
                        adlift_campaign["campaign_period_start"].strip()
                        if _nonempty_str(adlift_campaign.get("campaign_period_start"))
                        else None
                    ),
                    "campaign_period_end": (
                        adlift_campaign["campaign_period_end"].strip()
                        if _nonempty_str(adlift_campaign.get("campaign_period_end"))
                        else None
                    ),
                    "observation_count": (
                        len(adlift_campaign["observations"])
                        if isinstance(adlift_campaign.get("observations"), list)
                        else None
                    ),
                } if self.journey_id == "growth" else None,
                "price_action_decision": (
                    str(_as_dict(_as_dict(self.writes.get("price_action")).get("body")).get("decision") or "").strip()
                    or None
                ) if self.journey_id == "growth" else None,
                "intake_reason_digest": outcome_content_digest({
                    "reason": str(_as_dict(_as_dict(self.writes.get("decide")).get("body")).get("reason") or "").strip()
                }) if self.journey_id == "intake" else None,
                "policy_probe": {
                    "source_id": _as_dict(self.writes.get("policy_probe")).get("source_id"),
                    "scope": dict(_as_dict(_as_dict(_as_dict(self.writes.get("policy_probe")).get("body")).get("scope"))),
                    "original_url_digest": outcome_content_digest({
                        "original_url": _as_dict(_as_dict(self.writes.get("policy_probe")).get("body")).get("original_url")}),
                    "submission_body_digest": outcome_content_digest(_as_dict(_as_dict(self.writes.get("policy_probe")).get("body"))),
                    "reason_digest": outcome_content_digest({
                        "reason": str(_as_dict(_as_dict(self.writes.get("policy_probe")).get("body")).get("reason") or "").strip()
                    }),
                } if self.journey_id == "intake" else None,
            },
        }


def _scope_evidence_class(document: Mapping[str, Any]) -> str | None:
    raw_class = document.get("evidence_class", EVIDENCE_LIVE)
    return raw_class if type(raw_class) is str and raw_class in EVIDENCE_CLASSES else None


def scope_release_failures(
    document: Mapping[str, Any], *, release_sha: str, manifest_digest: str
) -> list[tuple[str, str]]:
    """``(field, reason)`` for each release field the authorization does not name."""

    failures: list[tuple[str, str]] = []
    if str(document.get("release_sha") or "").lower() != release_sha:
        failures.append(
            ("release_sha", "scope authorization is not bound to the expected release SHA")
        )
    if not manifest_digest or document.get("manifest_digest") != manifest_digest:
        failures.append(
            ("manifest_digest", "scope authorization is not bound to the admitted manifest digest")
        )
    return failures


def parse_scope(
    document: Mapping[str, Any] | None, *, binding: ReleaseBinding,
    evidence_class: str = EVIDENCE_LIVE,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Validate the top-level authorization; per-journey checks run later."""

    if not isinstance(document, Mapping):
        return {}, {}, [f"no journey scope authorization ({SCOPE_ENV})"]
    errors: list[str] = []
    # Old full scopes predate this label. A SIMULATED collection requires an
    # explicit matching scope; a LIVE caller cannot relabel that authorization.
    # This metadata is not proof of isolation, tenant or invitations; those are
    # read back from the deployed release.
    scope_class = _scope_evidence_class(document)
    if scope_class is None:
        errors.append("scope evidence_class must be LIVE or SIMULATED")
    elif scope_class != evidence_class:
        errors.append("scope evidence_class differs from the requested evidence class")
    if document.get("kind") != SCOPE_KIND:
        errors.append(f"scope kind must be {SCOPE_KIND!r}")
    if document.get("schema_version") != SCOPE_SCHEMA_VERSION:
        errors.append(f"scope schema_version must be {SCOPE_SCHEMA_VERSION}")
    errors.extend(
        reason
        for _, reason in scope_release_failures(
            document, release_sha=binding.release_sha, manifest_digest=binding.manifest_digest
        )
    )
    for key in ("authorized_by", "authorization_ref"):
        if not _nonempty_str(document.get(key)):
            errors.append(f"scope authorization is missing {key}")
    journeys = document.get("journeys")
    if not isinstance(journeys, Mapping):
        errors.append("scope authorization has no journeys")
        journeys = {}
    header = {
        "evidence_class": scope_class,
        # The release the authorization itself names, as it was presented.
        **{
            key: document[key] if isinstance(document.get(key), str) else None
            for key in ("release_sha", "manifest_digest")
        },
        "authorized_by": (
            document["authorized_by"].strip()
            if _nonempty_str(document.get("authorized_by"))
            else None
        ),
        "authorization_ref": (
            document["authorization_ref"].strip()
            if _nonempty_str(document.get("authorization_ref"))
            else None
        ),
    }
    return dict(journeys), header, errors


def _validate_scope_identity(
    spec: JourneySpec, entry: Mapping[str, Any]
) -> tuple[
    str | None,
    str | None,
    dict[str, str],
    dict[str, str | None],
    dict[str, str],
    dict[str, str],
    str,
    list[tuple[str, str]],
]:
    blockers: list[tuple[str, str]] = []
    tenant = _canonical_uuid(entry.get("tenant_id"))
    foreign_tenant = _canonical_uuid(entry.get("foreign_tenant_id"))
    if tenant is None:
        blockers.append(("scope-authorization", "tenant_id must be a tenant UUID"))
    if foreign_tenant is None or foreign_tenant == tenant:
        blockers.append(
            ("scope-authorization", "foreign_tenant_id must be a different tenant UUID")
        )
    actors = {
        str(k): v.strip()
        for k, v in _as_dict(entry.get("actors")).items()
        if isinstance(v, str) and v.strip()
    }
    account_ids = {
        str(k): _canonical_uuid(v) for k, v in _as_dict(entry.get("account_ids")).items()
    }
    for slot in spec.actors:
        if not account_ids.get(slot):
            blockers.append(
                (
                    "scope-authorization",
                    f"account_ids.{slot} must bind the authoritative account UUID",
                )
            )
        if slot not in actors:
            dependency = "named-approval" if slot == "approver" else "scope-authorization"
            blockers.append((dependency, f"actors.{slot} (the authorized account) is required"))
    subjects = [actors[slot] for slot in spec.actors if slot in actors]
    ids = [account_ids[slot] for slot in spec.actors if account_ids.get(slot)]
    if len(set(subjects)) != len(subjects) or len(set(ids)) != len(ids):
        blockers.append(("scope-authorization", "every journey actor must be a distinct account"))
    records = {
        str(k): v.strip()
        for k, v in _as_dict(entry.get("records")).items()
        if isinstance(v, str) and v.strip()
    }
    for key in spec.required_records:
        if key not in records:
            blockers.append(("business-data", f"records.{key} is not authorized in scope"))
    foreign = {
        str(k): v.strip()
        for k, v in _as_dict(entry.get("foreign_records")).items()
        if isinstance(v, str) and v.strip()
    }
    for key in spec.required_foreign:
        if key not in foreign:
            blockers.append(("scope-authorization", f"foreign_records.{key} is required"))
        elif records.get(key) == foreign[key]:
            blockers.append(
                ("scope-authorization", f"foreign_records.{key} must differ from records.{key}")
            )
    raw_approval_ref = entry.get("approval_ref")
    approval_ref = raw_approval_ref.strip() if isinstance(raw_approval_ref, str) else ""
    if spec.requires_named_approval and not approval_ref:
        blockers.append(("named-approval", "approval_ref (named business approval) is required"))
    return tenant, foreign_tenant, actors, account_ids, records, foreign, approval_ref, blockers


def journey_scope(
    spec: JourneySpec, entry: Any
) -> tuple[JourneyScope | None, list[tuple[str, str]]]:
    """Return the journey's scope, or ``(dependency, reason)`` blockers."""

    if not isinstance(entry, Mapping):
        return None, [("scope-authorization", f"no scope entry for journey {spec.journey_id}")]
    (
        tenant,
        foreign_tenant,
        actors,
        account_ids,
        records,
        foreign,
        approval_ref,
        blockers,
    ) = _validate_scope_identity(spec, entry)
    writes = {str(k): v for k, v in _as_dict(entry.get("writes")).items() if isinstance(v, Mapping)}
    for key, allowed in spec.writes_allowed.items():
        write = _as_dict(writes.get(key))
        raw_action = write.get("action")
        action = raw_action if isinstance(raw_action, str) else ""
        if action not in allowed:
            blockers.append(
                (
                    "scope-authorization",
                    f"writes.{key}.action={action or '<missing>'} not in {sorted(allowed)}",
                )
            )
        body = write.get("body")
        if not isinstance(body, Mapping):
            blockers.append(("scope-authorization", f"writes.{key}.body is required"))
        elif key in spec.action_fields and str(body.get(spec.action_fields[key]) or "") != action:
            blockers.append(
                (
                    "scope-authorization",
                    f"writes.{key}.body.{spec.action_fields[key]} must equal the authorized action",
                )
            )
        if isinstance(body, Mapping):
            if spec.journey_id == "operations" and key == "transition":
                if _operations_transition_reason(action, body) is None:
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.transition.body must follow the native StoreOps submission contract with a non-empty authored reason or notes field",
                        )
                    )
                if "issueId" in body and body.get("issueId") != records.get("issue_id"):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.transition.body.issueId must match records.issue_id",
                        )
                    )
                if "storeId" in body and not _nonempty_str(body.get("storeId")):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.transition.body.storeId must be a non-empty string",
                        )
                    )
                if "storeId" in body and records.get("store_id") and body.get("storeId") != records.get("store_id"):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.transition.body.storeId must match records.store_id",
                        )
                    )
                if (
                    action == "triage"
                    and "severity" in body
                    and body.get("severity") is not None
                    and (
                        not isinstance(body.get("severity"), str)
                        or body["severity"] not in STORE_OPS_ISSUE_SEVERITIES
                    )
                ):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.transition.body.severity must be a valid StoreOps severity",
                        )
                    )
            if spec.journey_id == "expansion" and key == "solve":
                if not _nonempty_str(body.get("reason")):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.solve.body.reason must supply an authored audit reason",
                        )
                    )
            if spec.journey_id == "expansion" and key == "decide":
                if body.get("actor_id") != account_ids.get("approver"):
                    blockers.append(("scope-authorization", "NetPlan decision actor_id must be the scoped authenticated approver UUID"))
                if set(body) - {"actor_id", "reason", "decision", "approval_receipt_id", "decided_at"}:
                    blockers.append(("scope-authorization", "NetPlan decision body must follow NetPlanDecisionPayload"))
                if _present(body.get("approval_receipt_id")) and body["approval_receipt_id"] != entry.get("approval_ref"):
                    blockers.append(("named-approval", "decision approval_receipt_id differs from scope"))
            if spec.journey_id == "governance" and key == "decision":
                # The receipt already requires an authored decision reason.
                # Refuse an incomplete scope before arming real mutations.
                if not isinstance(body.get("reason"), str) or not body["reason"].strip():
                    blockers.append(("scope-authorization", "governance decision requires a non-empty authored reason"))
                if _present(body.get("actorName")) and body["actorName"] != account_ids.get("primary"):
                    blockers.append(("scope-authorization", "governance actorName must bind the authenticated account UUID"))
                if isinstance(body.get("reason"), str) and body["reason"] != body["reason"].strip():
                    blockers.append(("scope-authorization", "governance reason must bind canonical trimmed content"))
            if spec.journey_id == "governance" and key == "export_evidence_package":
                for problem in _governance_export_body_problems(
                    body, expected_decision_id=records.get("evidence_decision_id")
                ):
                    blockers.append(("scope-authorization", problem))
            if spec.journey_id == "franchise" and key == "report":
                if not isinstance(body.get("category"), str) or not isinstance(body.get("message"), str) or not body["message"].strip():
                    blockers.append(("scope-authorization", "report category and non-empty message are required"))
                elif body["message"] != body["message"].strip():
                    blockers.append(("scope-authorization", "report message must bind the canonical trimmed content"))
            if spec.journey_id == "growth" and key == "price_action" and action == "approve":
                raw_reason = body.get("reason")
                if (
                    set(body) - {"actor_id", "reason", "decision", "approved_at"}
                    or body.get("actor_id") != account_ids.get("primary")
                    or _priceops_decision(body.get("decision")) is None
                    or not _nonempty_str(raw_reason)
                    or raw_reason != raw_reason.strip()
                ):
                    blockers.append(
                        (
                            "scope-authorization",
                            "PriceOps approval body must follow PriceOpsApprovalPayload with the "
                            "authenticated approver UUID, an approved/rejected decision and a "
                            "canonical trimmed reason",
                        )
                    )
            for path in spec.body_nonempty.get(key, ()):
                value = dig(body, path)
                if not isinstance(value, list) or not value:
                    blockers.append(
                        (
                            "scope-authorization",
                            f"writes.{key}.body.{path} must be a non-empty list",
                        )
                    )
            if key in spec.reason_rules:
                actions, path, minimum = spec.reason_rules[key]
                raw_reason = dig(body, path)
                if action in actions and (
                    not isinstance(raw_reason, str) or len(raw_reason.strip()) < minimum
                ):
                    blockers.append(
                        (
                            "scope-authorization",
                            f"writes.{key}.body.{path} needs at least {minimum} characters",
                        )
                    )
            if spec.journey_id == "intake" and key == "decide":
                if (
                    body.get("riskAcknowledged") is not True
                    or not str(body.get("riskSummary") or "").strip()
                ):
                    blockers.append(
                        (
                            "scope-authorization",
                            "intake decision requires authored riskSummary and riskAcknowledged=true",
                        )
                    )
            if spec.journey_id == "growth" and key == "adlift_job":
                if not _nonempty_str(body.get("reason")):
                    blockers.append(
                        (
                            "scope-authorization",
                            "writes.adlift_job.body.reason must supply an authored audit reason",
                        )
                    )
                campaigns = body.get("campaigns")
                if (
                    not isinstance(campaigns, list)
                    or len(campaigns) != 1
                    or not isinstance(campaigns[0], Mapping)
                    or str(campaigns[0].get("campaign_id") or "") != records.get("campaign_id")
                ):
                    blockers.append(
                        (
                            "scope-authorization",
                            "adlift campaigns must contain only the authorized campaign_id",
                        )
                    )
                else:
                    campaign = campaigns[0]
                    campaign_snapshots = _nonempty_string_list(campaign.get("source_snapshot_ids"))
                    if campaign_snapshots is None:
                        blockers.append(
                            (
                                "business-data",
                                "authorized campaign needs non-empty source_snapshot_ids provenance",
                            )
                        )
                    revision = campaign.get("campaign_configuration_revision")
                    if type(revision) is not int or revision < 1:
                        blockers.append(
                            (
                                "business-data",
                                "authorized campaign needs positive integer campaign_configuration_revision for canonical AdLift authority",
                            )
                        )
                    if not _nonempty_str(campaign.get("declared_data_version")):
                        blockers.append(
                            (
                                "business-data",
                                "authorized campaign needs non-empty declared_data_version provenance",
                            )
                        )
                    campaign_treatment = _nonempty_string_list(campaign.get("treatment_store_ids"))
                    if campaign_treatment is None:
                        blockers.append(
                            (
                                "scope-authorization",
                                "authorized campaign needs non-empty treatment_store_ids scope",
                            )
                        )
                    campaign_controls = _nonempty_string_list(
                        campaign.get("candidate_control_store_ids")
                    )
                    if campaign_controls is None:
                        blockers.append(
                            (
                                "scope-authorization",
                                "authorized campaign needs non-empty candidate_control_store_ids scope",
                            )
                        )
                    pre_start = _parse_iso_date(campaign.get("pre_period_start"))
                    pre_end = _parse_iso_date(campaign.get("pre_period_end"))
                    camp_start = _parse_iso_date(campaign.get("campaign_period_start"))
                    camp_end = _parse_iso_date(campaign.get("campaign_period_end"))
                    if (
                        pre_start is None
                        or pre_end is None
                        or camp_start is None
                        or camp_end is None
                        or not (pre_start <= pre_end < camp_start <= camp_end)
                    ):
                        blockers.append(
                            (
                                "business-data",
                                "authorized campaign needs valid pre_period_start <= pre_period_end < campaign_period_start <= campaign_period_end dates",
                            )
                        )
                    observations = campaign.get("observations")
                    allowed_stores = set(campaign_treatment or ()) | set(campaign_controls or ())
                    allowed_snapshots = set(campaign_snapshots or ())
                    seen_obs_snapshots: set[str] = set()
                    obs_valid = isinstance(observations, list) and bool(observations)
                    if obs_valid:
                        for obs in observations:
                            if not isinstance(obs, Mapping):
                                obs_valid = False
                                break
                            obs_store = obs.get("store_id")
                            obs_date = _parse_iso_date(obs.get("business_date") or obs.get("date"))
                            obs_snaps = _nonempty_string_list(obs.get("source_snapshot_ids"))
                            if (
                                not _nonempty_str(obs_store)
                                or (allowed_stores and obs_store.strip() not in allowed_stores)
                                or obs_date is None
                                or obs_snaps is None
                                or (allowed_snapshots and not (set(obs_snaps) <= allowed_snapshots))
                            ):
                                obs_valid = False
                                break
                            seen_obs_snapshots.update(obs_snaps)
                        if allowed_snapshots and seen_obs_snapshots != allowed_snapshots:
                            obs_valid = False
                    if not obs_valid:
                        blockers.append(
                            (
                                "business-data",
                                "authorized campaign needs non-empty observations with in-scope store_id, valid date, and complete source_snapshot_ids lineage",
                            )
                        )
    if spec.policy is not None:
        probe = _as_dict(writes.get("policy_probe"))
        probe_body = _as_dict(probe.get("body"))
        url = probe_body.get("original_url")
        if (not isinstance(url, str) or not url.startswith("https://")
                or probe.get("source_ref") != url or not str(probe.get("source_id") or "").strip()):
            blockers.append(("source", "writes.policy_probe needs its authorized HTTPS original_url, matching source_ref and source_id"))
        # This is scope authorization, not a replacement for native validation.
        # Never let native DTO defaults invent the author's operation scope.
        operation_scope = probe_body.get("scope")
        axes = {"brand_id", "region_id", "assigned_area_id", "heat_zone_id"}
        if (set(probe_body) != {"intake_method", "original_url", "scope", "reason"}
                or probe_body.get("intake_method") != "URL"
                or not isinstance(probe_body.get("reason"), str)
                or len(probe_body["reason"].strip()) < 3
                or not isinstance(operation_scope, dict) or set(operation_scope) != axes
                or any(value is not None and _canonical_uuid(value) is None
                       for value in _as_dict(operation_scope).values())):
            blockers.append(("scope-authorization", "writes.policy_probe.body requires authored native URL input, reason and all four explicit scope axes"))
        decision = _as_dict(writes.get("decide"))
        decision_action = decision.get("action")
        if isinstance(decision_action, str) and decision_action in {"revise", "duplicate"}:
            target = records.get("target_listing_id")
            if not target or _as_dict(decision.get("body")).get("targetListingId") != target:
                blockers.append(
                    (
                        "scope-authorization",
                        "revise/duplicate need a scoped target_listing_id and matching body.targetListingId",
                    )
                )
    if blockers:
        return None, blockers
    return (
        JourneyScope(
            journey_id=spec.journey_id,
            tenant_id=str(tenant),
            actors=actors,
            account_ids={k: str(v) for k, v in account_ids.items()},
            records=records,
            foreign_tenant_id=str(foreign_tenant),
            foreign=foreign,
            writes=writes,
            approval_ref=approval_ref,
        ),
        [],
    )


# ---------------------------------------------------------------------------
# Journey execution
# ---------------------------------------------------------------------------


@dataclass
class JourneyResult:
    journey_id: str
    selector: str
    status: str = STATUS_BLOCKED
    checks: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[dict[str, str]] = field(default_factory=list)
    actor: dict[str, Any] = field(default_factory=dict)
    scope: dict[str, Any] = field(default_factory=dict)
    #: API and Web release fields the BFF served to this journey.
    release_identity: dict[str, Any] | None = None
    preflight_passed: bool = False
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    correlation_ids: dict[str, str] = field(default_factory=dict)
    audit_refs: list[dict[str, Any]] = field(default_factory=list)
    job_refs: list[dict[str, Any]] = field(default_factory=list)
    negative_probes: dict[str, bool] = field(default_factory=dict)
    policy_outcome: dict[str, Any] | None = None
    #: actor slot -> the served authorization decision proving its grant.
    grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    ui_checks: list[dict[str, Any]] = field(default_factory=list)
    captured: dict[str, Any] = field(default_factory=dict)
    #: write -> bound response path -> the value the API actually served.
    write_readbacks: dict[str, dict[str, Any]] = field(default_factory=dict)
    ledger: RequestLedger = field(default_factory=RequestLedger)

    def check(self, ok: bool, name: str, detail: str, dependency: str) -> bool:
        self.checks.append(
            {"name": name, "ok": bool(ok), "detail": detail, "dependency": dependency}
        )
        if not ok:
            self.blockers.append({"check": name, "dependency": dependency, "detail": detail})
        return bool(ok)

    def settle(self) -> None:
        if not self.blockers:
            self.status = STATUS_PASSED
        elif any(b["dependency"] not in BLOCKING_DEPENDENCIES for b in self.blockers):
            self.status = STATUS_FAILED
        else:
            self.status = STATUS_BLOCKED

    def as_dict(self, redact: Callable[[Any], str]) -> dict[str, Any]:
        return {
            "journey": self.journey_id,
            "selector": self.selector,
            "status": self.status,
            "first_failure": (
                {**self.blockers[0], "detail": redact(self.blockers[0]["detail"])}
                if self.blockers else None
            ),
            "release_identity": self.release_identity,
            "preflight_passed": self.preflight_passed,
            "actor": self.actor,
            "scope": self.scope,
            "before": self.before,
            "after": self.after,
            "correlation_ids": dict(self.correlation_ids),
            "audit_refs": list(self.audit_refs),
            "job_refs": list(self.job_refs),
            "negative_probes": dict(self.negative_probes),
            "policy_outcome": self.policy_outcome,
            "captured": dict(self.captured),
            "write_readbacks": dict(self.write_readbacks),
            "ui_checks": [
                {**check, "detail": redact(check.get("detail", ""))} for check in self.ui_checks
            ],
            "requests": self.ledger.as_dict(),
            "checks": [{**check, "detail": redact(check["detail"])} for check in self.checks],
            "blockers": [
                {
                    **blocker,
                    "detail": redact(blocker["detail"]),
                    "next_action": DEPENDENCY_ACTIONS.get(
                        blocker["dependency"], "Investigate the journey."
                    ),
                }
                for blocker in self.blockers
            ],
        }


@dataclass(frozen=True)
class Credential:
    username: str
    password: str

    @property
    def configured(self) -> bool:
        return bool(self.username) and bool(self.password)


def _identity_reader_envs(foreign: bool) -> tuple[str, str]:
    if foreign:
        return FOREIGN_IDENTITY_READER_USERNAME_ENV, FOREIGN_IDENTITY_READER_PASSWORD_ENV
    return IDENTITY_READER_USERNAME_ENV, IDENTITY_READER_PASSWORD_ENV


def identity_reader_from_env(
    environ: Mapping[str, str], *, foreign: bool = False
) -> Credential:
    username_env, password_env = _identity_reader_envs(foreign)
    return Credential(
        username=environ.get(username_env, "").strip(),
        password=environ.get(password_env, ""),
    )


def credential_from_env(spec: JourneySpec, actor: str, environ: Mapping[str, str]) -> Credential:
    prefix = spec.env_prefix(actor)
    return Credential(
        username=environ.get(f"{prefix}_USERNAME", "").strip(),
        password=environ.get(f"{prefix}_PASSWORD", ""),
    )


# ---------------------------------------------------------------------------
# Browser assertions (live Playwright program)
# ---------------------------------------------------------------------------

#: The live Playwright program and its config. The config has no webServer,
#: no injected role/tenant headers and no retries; the program signs in
#: through the password form and never intercepts a request.
LIVE_UI_CONFIG = "tests/e2e/live/playwright.live.config.ts"
LIVE_UI_PROGRAM = "tests/e2e/live/business-ui.live.ts"
LIVE_UI_COMMAND = (
    "npx",
    "--no-install",
    "playwright",
    "test",
    "--config",
    LIVE_UI_CONFIG,
    "--reporter=line",
)


@dataclass(frozen=True)
class UiOutcome:
    """What one browser assertion run proved (no secret is ever held)."""

    status: str
    command: tuple[str, ...]
    exit_code: int | None
    detail: str = ""


class UiDriver(Protocol):
    def available(self) -> tuple[bool, str]: ...

    def run(
        self,
        *,
        check: str,
        web_origin: str,
        path: str,
        credential: Credential,
        assertions: Sequence[Mapping[str, str]],
    ) -> UiOutcome: ...


class PlaywrightUiDriver:
    """Runs ``LIVE_UI_PROGRAM`` against the deployed Web origin.

    The credential reaches the child only through its environment; the
    recorded command carries no secret. A missing toolchain is ``BLOCKED``
    (``web``) and is detected before any write is armed.
    """

    def __init__(
        self,
        *,
        root: Path = ROOT,
        timeout_seconds: float = 300.0,
        runner: Callable[..., Any] | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        import shutil
        import subprocess

        self.root = root
        self.timeout_seconds = timeout_seconds
        self._run = runner or subprocess.run
        self._which = which or shutil.which

    def command(self) -> tuple[str, ...]:
        return LIVE_UI_COMMAND

    def available(self) -> tuple[bool, str]:
        if self._which("npx") is None:
            return False, "npx is not on PATH; the live Playwright program cannot run"
        for relative in (LIVE_UI_CONFIG, LIVE_UI_PROGRAM):
            if not (self.root / relative).is_file():
                return False, f"{relative} is missing"
        if not (self.root / "node_modules" / "@playwright" / "test").is_dir():
            return False, "@playwright/test is not installed (npm ci)"
        node = self._which("node")
        if node is None:
            return False, "node is not on PATH"
        # Launch and close a local blank browser, before writes are armed.
        # Package presence alone does not prove Chromium/binary dependencies.
        environment = {
            key: value for key, value in os.environ.items()
            if key in {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL",
                       "XDG_CACHE_HOME", "PLAYWRIGHT_BROWSERS_PATH"}
        }
        try:
            completed = self._run(
                [node, "-e", "require('@playwright/test').chromium.launch({headless:true})"
                 ".then(b=>b.close()).catch(()=>process.exit(1))"],
                cwd=str(self.root), env=environment, capture_output=True,
                text=True, timeout=30.0, check=False,
            )
        except Exception:
            return False, "local Chromium preflight could not launch"
        if completed.returncode != 0:
            return False, "local Chromium executable/dependencies are unavailable"
        return True, "local Chromium launch/close verified"

    def run(
        self,
        *,
        check: str,
        web_origin: str,
        path: str,
        credential: Credential,
        assertions: Sequence[Mapping[str, str]],
    ) -> UiOutcome:
        command = self.command()
        # No unrelated account, cloud, API or package-registry credential may
        # leak into the browser child. Dependencies must already be installed.
        allowed_env = {
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "TMPDIR",
            "TEMP",
            "TMP",
            "LANG",
            "LC_ALL",
            "CI",
            "NODE_ENV",
            "XDG_CACHE_HOME",
            "PLAYWRIGHT_BROWSERS_PATH",
        }
        env = {key: value for key, value in os.environ.items() if key in allowed_env}
        env.update(
            {
                "ODP_LIVE_UI_BASE_URL": web_origin,
                "ODP_LIVE_UI_CHECK": check,
                "ODP_LIVE_UI_PATH": path,
                "ODP_LIVE_UI_USERNAME": credential.username,
                "ODP_LIVE_UI_PASSWORD": credential.password,
                "ODP_LIVE_UI_ASSERTIONS": json.dumps(list(assertions), sort_keys=True),
            }
        )
        try:
            completed = self._run(
                list(command),
                cwd=str(self.root),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001 - any spawn failure is BLOCKED
            return UiOutcome(STATUS_BLOCKED, command, None, f"{type(exc).__name__}: {exc}")
        # Browser diagnostics can contain form values/URLs. Never copy them
        # into the durable receipt, even if the configured password is redacted.
        status = STATUS_PASSED if completed.returncode == 0 else STATUS_FAILED
        return UiOutcome(status, command, int(completed.returncode), "live browser finished")


#: Failures returned by ``verify_business_invitation_provenance`` that reflect
#: tenant or store-scope isolation violations rather than invite/role faults.
STORE_SCOPE_PROVENANCE_FAILURES = frozenset(
    {
        "expected_tenant_invalid",
        "foreign_tenant_invalid",
        "cross_tenant_record",
        "record_tenant_mismatch",
        "cross_tenant_principal",
        "principal_tenant_mismatch",
        "event_tenant_mismatch",
        "scope_invalid",
        "accept_scope_mismatch",
        "preset_scope_mismatch",
        "principal_scope_mismatch",
        "store_scope_conflict",
        "cross_store_scope",
        "store_scope_missing",
        "store_scope_mismatch",
    }
)
INVITATION_UNAVAILABLE_MISSING_EVIDENCE = (
    "authenticated_identity_accounts_readback",
    "authenticated_identity_audit_trail_readback",
    "authenticated_self_principal_readback",
)
SIMULATED_ACCEPTANCE_OWNER = "ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001"


def _denied_write_roles(spec: JourneySpec) -> frozenset[str]:
    return (
        spec.actor_roles.get(spec.writes[0].actor, frozenset())
        if spec.writes
        else frozenset()
    )


def _slot_business_role_requirements(
    spec: JourneySpec, slot: str
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(required_any_roles, forbidden_roles)`` for ``slot`` under ``spec``."""
    required = spec.actor_roles.get(slot, frozenset())
    if spec.journey_id == "governance":
        primary_roles = spec.actor_roles.get("primary", frozenset())
        exporter_roles = spec.actor_roles.get("exporter", frozenset())
        if slot == "primary":
            return required, exporter_roles
        if slot in {"exporter", "foreign_exporter"}:
            return required, primary_roles
        if slot == "denied":
            return required, primary_roles | exporter_roles
        return required, frozenset()
    forbidden = _denied_write_roles(spec) if slot == "denied" else frozenset()
    return required, forbidden


def _slot_audit_roles(spec: JourneySpec, slot: str) -> frozenset[str]:
    """Audit roles SIMULATED provenance admits for ``slot``: the governance exporters only."""
    if spec.journey_id == "governance" and slot in {"exporter", "foreign_exporter"}:
        return spec.actor_roles.get(slot, frozenset()) & SIMULATED_AUDIT_ROLES
    return frozenset()


def _slot_business_roles_authorized(
    spec: JourneySpec, slot: str, roles: Collection[str]
) -> bool:
    """Single authoritative role rule shared by sign-in, provenance, and receipt checks."""
    role_values = set(roles)
    required, forbidden = _slot_business_role_requirements(spec, slot)
    return (
        bool(role_values & required)
        and "platform_admin" not in role_values
        and not (role_values & forbidden)
    )


@dataclass(frozen=True)
class IdentityProvenanceReadback:
    """One tenant's authenticated identity/audit/principal readback for SIMULATED checks."""

    release_sha: str
    manifest_digest: str
    evidence_class: str
    tenant_id: str
    users: Sequence[Mapping[str, Any]]
    audit_events: Sequence[Mapping[str, Any]]
    principals: Mapping[str, Mapping[str, Any]]


class JourneyRunner:
    """Execute one journey against the deployed Web origin."""

    def __init__(
        self,
        spec: JourneySpec,
        *,
        web: HttpClient,
        web_origin: str,
        scope: JourneyScope,
        binding: ReleaseBinding,
        credentials: Mapping[str, Credential],
        run_id: str,
        result: JourneyResult,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        job_deadline_seconds: float = 600.0,
        poll_interval_seconds: float = 10.0,
        ui_driver: UiDriver | None = None,
        earlier_identities: Collection[tuple[str, str]] = (),
        evidence_class: str = EVIDENCE_LIVE,
        identity_reader: Credential | None = None,
        foreign_identity_reader: Credential | None = None,
        seen_invitation_bindings: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.spec = spec
        self.scope = scope
        #: Audit identities the journeys before this one already rest on.
        self.earlier_identities = earlier_identities
        self.evidence_class = evidence_class
        #: SIMULATED only: the administrator account that reads identity records.
        self.identity_reader = identity_reader
        #: SIMULATED only: the same, for the foreign tenant's own records.
        self.foreign_identity_reader = foreign_identity_reader
        self.seen_invitation_bindings = (
            seen_invitation_bindings if seen_invitation_bindings is not None else {}
        )
        self.binding = binding
        self.credentials = credentials
        self.run_id = run_id
        self.result = result
        self.http = LedgerHttp(web, result.ledger)
        self.origin = web_origin
        self.cookies: dict[str, dict[str, str]] = {}
        #: account UUID -> the principal the API served for that signed-in actor.
        self.principals: dict[str, dict[str, Any]] = {}
        self.captured: dict[str, Any] = {}
        self.monotonic = monotonic
        self.sleep = sleep
        self.job_deadline_seconds = job_deadline_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.ui_driver = ui_driver
        self._sequence = 0
        #: actor slot -> correlation id of an authorized read it performed.
        self.grant_reads: dict[str, str] = {}
        self.before_payload: dict[str, Any] = {}
        self.after_payload: dict[str, Any] = {}
        self.write_responses: dict[str, dict[str, Any]] = {}
        #: The contract-valid export reply, what was derived or read back for it, and its
        #: matched audit ref. The receipt gets none of it before commit_governance_export().
        self._pending_export_reply: dict[str, Any] = {}
        self._pending_export_captured: dict[str, Any] = {}
        self._pending_export_audit_ref: dict[str, Any] | None = None
        self.before_listings: dict[str, dict[str, Any]] = {}
        #: How the AdLift POST answered, with ADLIFT_POST_REPORT_FIELDS if it
        #: answered with the report itself.
        self._adlift_post: dict[str, Any] = {}
        #: operations: the foreign issue as its own tenant was served it, and that evidence.
        self._foreign_issue: dict[str, Any] = {}
        self._foreign_issue_view: dict[str, Any] = {}

    def _ensure_actor_summary(self) -> None:
        if not self.result.actor:
            self.result.actor = {
                "tenant_id": self.scope.tenant_id,
                "subjects": dict(self.scope.actors),
                "account_ids": dict(self.scope.account_ids),
                "expected_business_roles": {
                    slot: sorted(self.spec.actor_roles.get(slot, frozenset()))
                    for slot in self.spec.actors
                },
                # Filled only from served authorization decisions (prove_grants).
                "verified_grants": self.result.grants,
                "verified_business_roles": {},
                "operator_role": self.spec.operator_role or None,
                "approval_ref": self.scope.approval_ref or None,
            }

    def _slot_store_requirements(self, slot: str) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
        """Return ``(required_store_ids, forbidden_store_ids, require_explicit_store_scope)``."""
        required: list[str] = []
        forbidden: list[str] = []
        explicit = False
        if slot == "foreign_reader":
            # Its own store is the foreign one, and the home store is the one it may not hold.
            return (
                tuple(filter(None, [self.scope.foreign.get("store_id")])),
                tuple(filter(None, [self.scope.records.get("store_id")])),
                False,
            )
        foreign_store = self.scope.foreign.get("store_id")
        if _nonempty_str(foreign_store):
            forbidden.append(foreign_store.strip())

        if self.spec.journey_id == "franchise":
            own_store = self.scope.records.get("store_id")
            if slot == "primary":
                explicit = True
                if _nonempty_str(own_store):
                    required.append(own_store.strip())
        elif self.spec.journey_id == "operations":
            own_store = self.scope.records.get("store_id") or _as_dict(
                _as_dict(self.scope.writes.get("transition")).get("body")
            ).get("storeId")
            if slot == "primary" and _nonempty_str(own_store):
                required.append(str(own_store).strip())
        elif self.spec.journey_id == "expansion":
            own_store = self.scope.records.get("rebalance_store_id") or self.scope.records.get("store_id")
            foreign_rebalance_store = self.scope.foreign.get("rebalance_store_id")
            if _nonempty_str(foreign_rebalance_store):
                forbidden.append(foreign_rebalance_store.strip())
            if slot in {"primary", "approver"} and _nonempty_str(own_store):
                required.append(own_store.strip())
        elif self.spec.journey_id == "growth" and slot == "marketer":
            campaigns = _as_dict(_as_dict(self.scope.writes.get("adlift_job")).get("body")).get("campaigns")
            if isinstance(campaigns, list) and campaigns and isinstance(campaigns[0], Mapping):
                treatment = _nonempty_string_list(campaigns[0].get("treatment_store_ids")) or []
                required.extend(treatment)

        return (
            tuple(dict.fromkeys(required)),
            tuple(dict.fromkeys(forbidden)),
            explicit,
        )

    def read_identity_provenance(
        self, *, foreign: bool = False
    ) -> IdentityProvenanceReadback | None:
        """Read one tenant's own identity records as that tenant's administrator.

        Release and tenant come from what the deployment served in this
        administrator's own session, never from the scope or the other tenant's
        read, so the comparison in ``verify_business_invitation_provenance`` is
        between independent sources.
        """
        reader = self.foreign_identity_reader if foreign else self.identity_reader
        label = "foreign_identity_reader" if foreign else "identity_reader"
        expected_tenant = self.scope.foreign_tenant_id if foreign else self.scope.tenant_id
        username_env, password_env = _identity_reader_envs(foreign)
        missing = [
            name
            for name, value in (
                (username_env, reader.username if reader is not None else ""),
                (password_env, reader.password if reader is not None else ""),
            )
            if not value
        ]
        if not self.result.check(
            not missing,
            f"{label}:credential",
            f"missing {'/'.join(missing)}" if missing else f"{username_env}/{password_env} are set",
            "business-credential",
        ):
            return None
        assert reader is not None
        signed_in, cookies, detail = self._password_login(reader, "/operator?view=admin")
        if not self.result.check(
            signed_in, f"{label}:password_login", detail, "business-credential"
        ):
            return None
        session = self._session_get("/auth/session", cookies)
        principal = self._session_get(PRINCIPAL_PATH, cookies)
        account = _canonical_uuid(principal.payload.get("account_id"))
        tenant = _canonical_uuid(principal.payload.get("tenant_id"))
        roles = principal.payload.get("roles")
        if not self.result.check(
            not session.failed
            and session.status == 200
            and not principal.failed
            and principal.status == 200
            and account is not None
            and session.payload.get("subject") == account
            and tenant is not None
            and tenant == expected_tenant
            and isinstance(roles, list)
            and "platform_admin" in roles
            and account not in self.scope.account_ids.values(),
            f"{label}:principal",
            f"session={session.status} principal={principal.status} (expected a platform "
            f"administrator of tenant {expected_tenant} that fills no journey slot)",
            "business-role",
        ):
            return None
        users = self._session_get(USER_ADMIN_PROBE_PATH, cookies)
        trail = self._session_get(IDENTITY_AUDIT_PATH, cookies)
        user_rows = users.payload.get("users")
        event_rows = trail.payload.get("events")
        if not self.result.check(
            not users.failed
            and users.status == 200
            and _object_rows(user_rows)
            and not trail.failed
            and trail.status == 200
            and _object_rows(event_rows),
            f"{label}:readback",
            f"users={users.status} auditTrail={trail.status}",
            "business-role",
        ):
            return None
        identity = self._session_get(RELEASE_IDENTITY_PATH, cookies)
        served = (
            served_release_identity(identity.payload)
            if not identity.failed and identity.status == 200
            else {}
        )
        return IdentityProvenanceReadback(
            release_sha=served.get("release_sha", ""),
            manifest_digest=served.get("manifest_digest", ""),
            evidence_class=self.evidence_class,
            tenant_id=str(tenant),
            users=user_rows,
            audit_events=event_rows,
            principals=dict(self.principals),
        )

    def _identity_readback_errors(
        self, readback: IdentityProvenanceReadback, expected_tenant: str | None
    ) -> list[str]:
        """Why ``readback`` is not ``expected_tenant``'s own read of the admitted release."""
        errors: list[str] = []
        if readback.evidence_class != EVIDENCE_SIMULATED:
            errors.append(
                f"evidence_class={readback.evidence_class!r} (expected {EVIDENCE_SIMULATED!r})"
            )
        if (
            not isinstance(readback.release_sha, str)
            or readback.release_sha.strip().lower() != self.binding.release_sha
        ):
            errors.append("release_sha differs from admitted release")
        if readback.manifest_digest != self.binding.manifest_digest:
            errors.append("manifest_digest differs from admitted release")
        if expected_tenant is None or _canonical_uuid(readback.tenant_id) != expected_tenant:
            errors.append("tenant_id differs from the tenant this readback must cover")
        # Both administration reads filter by tenant, so one other row means a mixed read.
        if any(
            _canonical_uuid(_as_dict(user.get("scope")).get("tenant_id")) != expected_tenant
            for user in readback.users
        ) or any(
            _canonical_uuid(_as_dict(event.get("metadata")).get("tenant_id")) != expected_tenant
            for event in readback.audit_events
        ):
            errors.append("rows of another tenant are mixed into this readback")
        return errors

    def verify_business_invitation_provenance(
        self,
        readback_input: IdentityProvenanceReadback | None,
        foreign_readback_input: IdentityProvenanceReadback | None = None,
    ) -> bool:
        """Verify every journey actor against its own tenant's invite/accept/principal reads."""
        self._ensure_actor_summary()
        provenance_summary = self.result.actor.setdefault("invitation_provenance", {})
        all_invitation_ok = True
        all_store_scope_ok = True
        failed_invitation_slots: list[str] = []
        failed_store_slots: list[str] = []
        readback_problems: list[str] = []

        for slot in self.spec.actors:
            expected_account_id = self.scope.account_ids[slot]
            expected_username = self.scope.actors[slot]
            expected_slot_tenant = _slot_expected_tenant(
                self.scope.tenant_id, self.scope.foreign_tenant_id, slot
            )
            readback = foreign_readback_input if slot in FOREIGN_ACTOR_SLOTS else readback_input
            errors = (
                ["identity readback from the deployed identity API is unavailable"]
                if readback is None
                else self._identity_readback_errors(readback, expected_slot_tenant)
            )
            if readback is None or errors:
                provenance_summary[slot] = {
                    "status": "UNVERIFIED",
                    "evidence_class": EVIDENCE_SIMULATED,
                    "account_id": expected_account_id,
                    "username": expected_username,
                    **({} if readback is None else {"failures": ["same_version_readback_mismatch"]}),
                    "missing_evidence": list(INVITATION_UNAVAILABLE_MISSING_EVIDENCE),
                    "responsible_owner": SIMULATED_ACCEPTANCE_OWNER,
                }
                all_invitation_ok = all_store_scope_ok = False
                failed_invitation_slots.append(slot)
                failed_store_slots.append(slot)
                readback_problems.append(f"tenant {expected_slot_tenant}: {'; '.join(errors)}")
                continue
            matched_users = [
                user
                for user in readback.users
                if isinstance(user, Mapping)
                and (
                    user.get("subject_id") == expected_account_id
                    or (
                        isinstance(user.get("username"), str)
                        and user["username"].lower() == expected_username.lower()
                    )
                )
            ]
            duplicate_record = len(matched_users) > 1
            record = matched_users[0] if len(matched_users) == 1 else None
            principal = (
                readback.principals.get(expected_account_id)
                if isinstance(readback.principals, Mapping)
                else None
            )
            if not isinstance(principal, Mapping):
                principal = None
            required_stores, forbidden_stores, explicit_store = self._slot_store_requirements(slot)
            required_roles, forbidden_roles = _slot_business_role_requirements(self.spec, slot)

            foreign_slot_tenant = (
                self.scope.tenant_id if slot in FOREIGN_ACTOR_SLOTS else self.scope.foreign_tenant_id
            )
            check = _verify_business_invitation_provenance(
                record,
                readback.audit_events,
                principal=principal,
                expected_tenant_id=expected_slot_tenant,
                foreign_tenant_id=foreign_slot_tenant,
                expected_account_id=expected_account_id,
                expected_username=expected_username,
                required_any_roles=required_roles,
                forbidden_roles=forbidden_roles,
                allowed_audit_roles=_slot_audit_roles(self.spec, slot),
                required_store_ids=required_stores,
                forbidden_store_ids=forbidden_stores,
                require_explicit_store_scope=explicit_store,
            )
            failures = list(check.failures)
            if duplicate_record:
                failures = [f for f in failures if f != "identity_record_missing"]
                failures.insert(0, "duplicate_identity_record")

            provenance = check.provenance if not duplicate_record else None
            if slot == "denied" and "expected_role_missing" in failures:
                failures.append("denied_role_not_in_journey_spec")
            if provenance is not None:
                if not _slot_business_roles_authorized(self.spec, slot, provenance["roles"]):
                    failures.append("expected_role_missing")
                    if slot == "denied":
                        failures.append("denied_role_not_in_journey_spec")
                    provenance = None
            if provenance is not None:
                binding_keys = (
                    ("invitation_id", str(provenance["invitation_id"])),
                    ("issue_event_id", str(provenance["issue_event_id"])),
                    ("accept_event_id", str(provenance["accept_event_id"])),
                )
                conflict = any(
                    key in self.seen_invitation_bindings
                    and self.seen_invitation_bindings[key] != provenance["account_id"]
                    for key in binding_keys
                )
                if conflict:
                    failures.append("duplicate_invitation_across_accounts")
                    provenance = None
                else:
                    for key in binding_keys:
                        self.seen_invitation_bindings[key] = str(provenance["account_id"])

            deduped_failures = tuple(dict.fromkeys(failures))
            store_failures = [f for f in deduped_failures if f in STORE_SCOPE_PROVENANCE_FAILURES]
            invitation_failures = [
                f for f in deduped_failures if f not in STORE_SCOPE_PROVENANCE_FAILURES
            ]
            # Missing or duplicate identity/principal prevents proving store scope.
            store_unprovable = bool(
                {
                    "identity_record_missing",
                    "identity_record_invalid",
                    "duplicate_identity_record",
                    "principal_readback_missing",
                }
                & set(deduped_failures)
            )
            invitation_ok = provenance is not None and not invitation_failures
            store_ok = provenance is not None and not store_failures and not store_unprovable

            self.result.check(
                invitation_ok,
                f"actor:{slot}_invitation_provenance",
                (
                    f"invitation={provenance['invitation_id']} roles={provenance['roles']}"
                    if invitation_ok and provenance is not None
                    else f"failures={list(invitation_failures or deduped_failures)}"
                ),
                "business-role",
            )
            self.result.check(
                store_ok,
                f"actor:{slot}_store_scope",
                (
                    f"tenant={provenance['tenant_id']} store_ids={provenance['store_ids']}"
                    if store_ok and provenance is not None
                    else f"failures={list(store_failures or deduped_failures)}"
                ),
                "scope-authorization",
            )
            if not invitation_ok:
                all_invitation_ok = False
                failed_invitation_slots.append(slot)
            if not store_ok:
                all_store_scope_ok = False
                failed_store_slots.append(slot)

            if provenance is not None and invitation_ok and store_ok:
                self.result.actor["verified_business_roles"][slot] = list(provenance["roles"])
                provenance_summary[slot] = {
                    "status": "VERIFIED",
                    "evidence_class": EVIDENCE_SIMULATED,
                    **provenance,
                }
            else:
                failed_entry: dict[str, Any] = {
                    "status": "FAILED",
                    "evidence_class": EVIDENCE_SIMULATED,
                    "account_id": expected_account_id,
                    "username": expected_username,
                    "failures": list(deduped_failures),
                    "responsible_owner": SIMULATED_ACCEPTANCE_OWNER,
                }
                if slot == "denied" and "denied_role_not_in_journey_spec" in deduped_failures:
                    failed_entry["missing_evidence"] = ["denied_role_not_in_journey_spec"]
                provenance_summary[slot] = failed_entry

        readback_detail = "".join(f"; {p}" for p in dict.fromkeys(readback_problems))
        self.result.check(
            all_invitation_ok,
            "preflight:business_invitation",
            (
                f"verified SIMULATED invitation/acceptance/principal provenance for {list(self.spec.actors)}"
                if all_invitation_ok
                else f"failed business invitation provenance for slots={failed_invitation_slots}"
                f"{readback_detail}"
            ),
            "business-role",
        )
        self.result.check(
            all_store_scope_ok,
            "preflight:business_store_scope",
            (
                f"verified SIMULATED tenant/store scope for {list(self.spec.actors)}"
                if all_store_scope_ok
                else f"failed business tenant/store scope for slots={failed_store_slots}"
                f"{readback_detail}"
            ),
            "scope-authorization",
        )
        return all_invitation_ok and all_store_scope_ok

    # -- plumbing ---------------------------------------------------------

    def _correlation(self, label: str) -> str:
        self._sequence += 1
        return f"{self.run_id}-{self.spec.journey_id}-{self._sequence:02d}-{label}"

    def variables(self) -> dict[str, Any]:
        return {
            "record": dict(self.scope.records),
            "account": dict(self.scope.account_ids),
            "foreign": dict(self.scope.foreign),
            "write": {
                key: {
                    **_as_dict(_as_dict(value).get("body")),
                    **{k: v for k, v in _as_dict(value).items() if k != "body"},
                }
                for key, value in self.scope.writes.items()
            },
            "captured": dict(self.captured),
            "governance": governance_outcome(
                str(_as_dict(self.scope.writes.get("decision")).get("action")),
                _as_dict(_as_dict(self.scope.writes.get("decision")).get("body")),
            ),
            "governance_export": governance_export_outcome(
                _as_dict(_as_dict(self.scope.writes.get("export_evidence_package")).get("body")),
                decision_id=self.scope.records.get("evidence_decision_id"),
            ),
            "correlation": dict(self.result.correlation_ids),
            "approval_ref": self.scope.approval_ref,
            "tenant_id": self.scope.tenant_id,
        }

    def path_of(self, dotted: str) -> str:
        return render(dotted, self.variables(), quote=False)

    def send(
        self,
        step: Step,
        *,
        actor: str | None = None,
        label: str = "",
        body_override: Mapping[str, Any] | None = None,
    ) -> tuple[Response, str]:
        acting = actor or step.actor
        correlation_id = self._correlation(label or step.name)
        variables = self.variables()
        path = render(step.path, variables, quote=True)
        headers = {
            "accept": "application/json",
            "x-correlation-id": correlation_id,
            "origin": self.origin,
            "cookie": _cookie_header(self.cookies.get(acting, {})),
        }
        op_role = self.spec.operator_role_for(acting)
        if op_role:
            headers["x-operator-role"] = op_role
        body: dict[str, Any] | None = None
        if body_override is not None:
            body = copy.deepcopy(dict(body_override))
        else:
            if step.body_from:
                body = dict(_as_dict(_as_dict(self.scope.writes.get(step.body_from)).get("body")))
            if step.body_overrides:
                body = dict(body or {})
                for key, template in step.body_overrides.items():
                    body[key] = render(template, variables, quote=False)
        if step.if_match_capture:
            version = self.captured.get(step.if_match_capture)
            if type(version) is not int or version < 1:
                raise PreflightViolation("observed resource version is required before sending a command")
            headers["if-match"] = f'W/"{version}"'
        if body is not None:
            headers["content-type"] = "application/json"
        if step.idempotent and step.method.upper() in MUTATING_METHODS:
            headers["idempotency-key"] = f"idem-{correlation_id}"
        response = self.http.request(
            step.method, path, headers=headers, body=body, worker_trigger=step.worker_trigger
        )
        return response, correlation_id

    def identity(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        record_id = dig(payload, self.path_of(self.spec.record_id_path))
        if not _present(record_id):
            return None
        identity = copy.deepcopy({
            "record_id": record_id,
            "state": {path: dig(payload, self.path_of(path)) for path in self.spec.state_paths},
        })
        if self.spec.journey_id == "expansion":
            proof = identity["state"].get("approval_disclosure_readiness")
            if isinstance(proof, dict):
                # GET observation time is not mutable business/disclosure state.
                # Retain all policy/solve/action/ack fields in identity; record
                # the observed times separately in the receipt's captures.
                proof.pop("checked_at", None)
        return identity

    def _mismatches(self, payload: Any, bindings: Mapping[str, str]) -> list[str]:
        """``path=served (expected wanted)`` for every binding that does not hold."""

        mismatched: list[str] = []
        for path, template in bindings.items():
            served = dig(payload, self.path_of(path))
            wanted = self.path_of(template)
            if not _binding_matches(path, served, wanted):
                mismatched.append(f"{path}={served!r} (expected {wanted!r})")
        return mismatched

    def _served_bindings(self, payload: Any, bindings: Mapping[str, str]) -> dict[str, Any]:
        """The values actually served for ``bindings``, kept as receipt evidence."""

        return {path: copy.deepcopy(dig(payload, self.path_of(path))) for path in bindings}

    def _missing(self, payload: Any, paths: Sequence[str]) -> list[str]:
        return [path for path in paths if not _present(dig(payload, self.path_of(path)))]

    def _empty_lists(self, payload: Any, paths: Sequence[str]) -> list[str]:
        empty: list[str] = []
        for path in paths:
            value = dig(payload, self.path_of(path))
            if not isinstance(value, list) or not value:
                empty.append(path)
        return empty

    # -- preflight --------------------------------------------------------

    def _password_login(
        self, credential: Credential, return_to: str
    ) -> tuple[bool, dict[str, str], str]:
        """Sign in through the Web password form: ``(ok, cookies, detail)``."""
        login = self.http.request(
            "POST",
            "/login",
            headers={"accept": "application/json", "origin": self.origin},
            body={
                "username": credential.username,
                "password": credential.password,
                "returnTo": return_to,
            },
        )
        cookies = {name: value for name, value in login.cookies.items() if value}
        signed_in = (
            not login.failed
            and login.status == 200
            and login.payload.get("ok") is True
            and login.payload.get("subject") == credential.username
            and bool(cookies)
        )
        detail = f"status={login.status} sessionCookie={'issued' if cookies else 'missing'}"
        return signed_in, cookies, detail

    def _session_get(self, path: str, cookies: Mapping[str, str]) -> Response:
        return self.http.request(
            "GET",
            path,
            headers={"accept": "application/json", "cookie": _cookie_header(cookies)},
        )

    def sign_in(self, actor: str) -> bool:
        expected_account_id = self.scope.account_ids[actor]
        signed_in, cookies, detail = self._password_login(
            self.credentials[actor], self.spec.selector
        )
        if not self.result.check(
            signed_in, f"session:{actor}_password_login", detail, "business-credential"
        ):
            return False
        self.cookies[actor] = cookies
        session = self._session_get("/auth/session", cookies)
        # /auth/session names the server-side account UUID, never the username.
        if not self.result.check(
            not session.failed
            and session.status == 200
            and session.payload.get("subject") == expected_account_id,
            f"session:{actor}_resolves_account",
            f"status={session.status}",
            "business-credential",
        ):
            return False
        principal = self._session_get(PRINCIPAL_PATH, cookies)
        roles = principal.payload.get("roles")
        role_values = (
            set(roles)
            if isinstance(roles, list) and all(isinstance(role, str) for role in roles)
            else set()
        )
        expected_tenant = _slot_expected_tenant(
            self.scope.tenant_id, self.scope.foreign_tenant_id, actor
        )
        if not self.result.check(
            not principal.failed
            and principal.status == 200
            and principal.payload.get("account_id") == expected_account_id
            and _canonical_uuid(principal.payload.get("tenant_id")) == expected_tenant
            and _slot_business_roles_authorized(self.spec, actor, role_values),
            f"actor:{actor}_authoritative_roles",
            f"status={principal.status} actualRoles={sorted(role_values)} account/tenant bound to scope",
            "business-role",
        ):
            return False
        self.principals[expected_account_id] = copy.deepcopy(principal.payload)
        self.result.actor["verified_business_roles"][actor] = sorted(role_values)
        probe = self._session_get(USER_ADMIN_PROBE_PATH, cookies)
        return self.result.check(
            not probe.failed and probe.status in DENIED_STATUSES,
            f"actor:{actor}_not_platform_admin",
            (
                f"{USER_ADMIN_PROBE_PATH} status={probe.status} (expected 401/403; an account "
                "served user administration is not a business actor)"
            ),
            "business-role",
        )

    def read_record(self) -> dict[str, Any] | None:
        response, correlation_id = self.send(self.spec.read)
        if not self.result.check(
            not response.failed and response.status in self.spec.read.expect,
            f"read:{self.spec.read.name}",
            _failure_detail(response, expected="200"),
            "business-data",
        ):
            return None
        self.grant_reads.setdefault(self.spec.read.actor, correlation_id)
        payload = response.payload
        markers = find_surrogate_values(payload)
        if self.spec.journey_id == "expansion":
            markers.extend(find_netplan_simulated_lease_markers(payload))
        if not self.result.check(
            not markers,
            f"read:{self.spec.read.name}:live",
            "none" if not markers else f"surrogatePaths={markers[:5]}",
            "data-binding",
        ):
            return None
        missing = self._missing(payload, self.spec.provenance_paths)
        if not self.result.check(
            not missing,
            f"read:{self.spec.read.name}:provenance",
            "complete" if not missing else f"missing={missing}",
            "business-data",
        ):
            return None
        if not self.bind_record(payload):
            return None
        model_missing = [
            path for path in self.spec.model_provenance_paths if not _present(dig(payload, path))
        ]
        if not self.result.check(
            not model_missing,
            f"read:{self.spec.read.name}:model_provenance",
            "complete" if not model_missing else f"missing={model_missing}",
            "model",
        ):
            return None
        for name, dotted in self.spec.read.capture.items():
            value = dig(payload, self.path_of(dotted))
            version_required = any(step.if_match_capture == name for step in self.spec.writes)
            if not self.result.check(
                type(value) is int and value > 0 if version_required else _present(value),
                f"read:{self.spec.read.name}:capture:{name}",
                "authoritative resource version required" if version_required else "read capture required",
                "business-data",
            ):
                return None
            self.captured[name] = value
            self.result.captured[name] = value
        for path, (allowed, dependency) in self.spec.allowed_values.items():
            value = dig(payload, self.path_of(path))
            if not self.result.check(
                allowed_value_served(value, allowed),
                f"read:{self.spec.read.name}:{path.split('.')[-1]}",
                f"{path}={value!r} allowed={sorted(allowed)}",
                dependency,
            ):
                return None
        if self.spec.journey_id == "intake":
            held_match = payload.get("matchResult")
            if not self.result.check(
                (held_match is None or isinstance(held_match, dict))
                and intake_decision_admissible(
                    _as_dict(_as_dict(self.identity(payload)).get("state")),
                    _as_dict(self.scope.writes.get("decide")).get("action"),
                    self.scope.records.get("target_listing_id"),
                ),
                "read:decision_admission",
                "the match held before the decision must admit it; a duplicate must already "
                "match the authorized existing listing",
                "scope-authorization",
            ):
                return None
            decided = _as_dict(self.scope.writes.get("decide")).get("action")
            unusable = intake_malformed_fields(payload, decided) or intake_unusable_fields(
                decided, payload["parsedFields"]
            )
            if not self.result.check(
                not unusable,
                "read:decision_fields",
                "complete"
                if not unusable
                else f"fields missing, malformed, invalid or masked for this decision: {unusable}",
                "business-data",
            ):
                return None
        if self.spec.journey_id == "intake" and _as_dict(self.scope.writes.get("decide")).get(
            "action"
        ) in {"create", "revise", "duplicate"}:
            snapshot, _ = self.send(Step("read_listing_inventory", "GET", f"{V1}/operator/network-listings"))
            rows = snapshot.payload.get("listings") if not snapshot.failed else None
            ids = (
                [row.get("id") if isinstance(row, dict) else None for row in rows]
                if isinstance(rows, list)
                else [None]
            )
            if not self.result.check(
                snapshot.status == 200
                and all(_nonempty_str(row_id) for row_id in ids)
                and len(set(ids)) == len(ids),
                "read:listing_inventory",
                "durable listing inventory with one row per id required before decision",
                "business-data",
            ):
                return None
            # The rows checked below are the rows kept as the before evidence.
            self.before_listings = {row["id"]: copy.deepcopy(row) for row in rows}
        if self.spec.journey_id == "intake" and _as_dict(self.scope.writes.get("decide")).get(
            "action"
        ) in {"revise", "duplicate"}:
            target = self.before_listings.get(str(self.scope.records.get("target_listing_id")))
            malformed_target = intake_malformed_target(
                _as_dict(self.scope.writes.get("decide")).get("action"), _as_dict(target)
            )
            if not self.result.check(
                target is not None
                and _canonical_uuid(target.get("tenantId")) == self.scope.tenant_id
                and not find_surrogate_values(target)
                and not malformed_target,
                "read:target_listing_binding",
                "target listing must exist in the authorized tenant"
                + (
                    f" with usable fields; missing or malformed: {malformed_target}"
                    if target is not None and malformed_target
                    else ""
                ),
                "business-data",
            ):
                return None
        if self.spec.journey_id == "intake" and _as_dict(self.scope.writes.get("decide")).get(
            "action"
        ) in {"revise", "duplicate"}:
            snapshot_id = payload.get("snapshotId")
            prior_evidence = _as_dict(
                self.before_listings.get(str(self.scope.records.get("target_listing_id")))
            ).get("sourceEvidence")
            if not self.result.check(
                _nonempty_str(snapshot_id)
                and isinstance(prior_evidence, list)
                and all(_nonempty_str(item) for item in prior_evidence)
                and snapshot_id not in prior_evidence,
                "read:target_snapshot_evidence",
                f"intake.snapshotId={snapshot_id!r} must be a snapshot the target listing does not "
                "cite yet; otherwise the decision leaves no attributable source evidence",
                "source",
            ):
                return None
        extra_responses: dict[str, tuple[Response, str]] = {}
        for extra in self.spec.extra_reads:
            extra_response, extra_correlation = self.send(extra)
            extra_responses[extra.name] = (extra_response, extra_correlation)
            extra_markers = (
                find_surrogate_values(extra_response.payload) if not extra_response.failed else []
            )
            if self.spec.journey_id == "expansion" and not extra_response.failed:
                extra_markers.extend(find_netplan_simulated_lease_markers(extra_response.payload))
            if not self.result.check(
                not extra_response.failed
                and extra_response.status in extra.expect
                and not extra_markers
                and not self._missing(extra_response.payload, extra.required)
                and not self._mismatches(extra_response.payload, extra.response_bindings),
                f"read:{extra.name}",
                _failure_detail(extra_response, expected="200 live")
                + (
                    (
                        " surrogateValuesPresent=True"
                        if self.spec.journey_id == "governance"
                        else f" surrogatePaths={extra_markers[:5]}"
                    )
                    if extra_markers
                    else ""
                ),
                "data-binding" if extra_markers else "business-data",
            ):
                return None
            self.grant_reads.setdefault(extra.actor, extra_correlation)
            for name, dotted in extra.capture.items():
                # Optional pre-write state (e.g. the latest report before the job).
                self.captured[name] = dig(extra_response.payload, self.path_of(dotted))
        if self.spec.journey_id == "growth":
            prev_id = self.captured.get("previous_report_id")
            if not self.result.check(
                _nonempty_str(prev_id),
                "read:read_adlift_report:report_id",
                f"report_id={prev_id!r} (expected non-empty string)",
                "business-data",
            ):
                return None
            prev_version = self.captured.get("previous_report_version")
            if not self.result.check(
                type(prev_version) is int and prev_version >= 1,
                "read:read_adlift_report:version",
                f"report_version={prev_version!r} (expected positive int)",
                "business-data",
            ):
                return None
            self.result.captured["previous_report_version"] = prev_version
            authorized_campaign = _as_dict(
                _as_dict(self.scope.as_receipt().get("authorized_outcomes")).get("adlift_campaign")
            )
            auth_treatment = _nonempty_string_list(authorized_campaign.get("treatment_store_ids"))
            auth_controls = _nonempty_string_list(
                authorized_campaign.get("candidate_control_store_ids")
            )
            prev_treatment = _nonempty_string_list(
                self.captured.get("previous_treatment_store_ids")
            )
            prev_report = (
                extra_response.payload
                if "extra_response" in locals() and not extra_response.failed
                else {}
            )
            prev_controls = _nonempty_string_list(prev_report.get("control_store_ids"))
            prev_matches = prev_report.get("matched_controls")
            prev_card = prev_report.get("report_card")
            prev_scope_errors: list[str] = []
            if prev_treatment is None:
                prev_scope_errors.append(
                    f"treatment_store_ids={prev_report.get('treatment_store_ids')!r} "
                    "(expected non-empty string list)"
                )
            elif auth_treatment is None or prev_treatment != auth_treatment:
                prev_scope_errors.append(
                    f"treatment_store_ids={prev_treatment!r} (expected {auth_treatment!r})"
                )
            if prev_controls is None:
                prev_scope_errors.append(
                    f"control_store_ids={prev_report.get('control_store_ids')!r} "
                    "(expected non-empty string list)"
                )
            elif auth_controls is None or not (set(prev_controls) <= set(auth_controls)):
                prev_scope_errors.append(
                    f"control_store_ids={prev_controls!r} "
                    f"(expected non-empty subset of {auth_controls!r})"
                )
            if not isinstance(prev_matches, list) or not prev_matches:
                prev_scope_errors.append(
                    f"matched_controls={prev_matches!r} (expected non-empty list)"
                )
            else:
                parsed_prev_matches: list[dict[str, str]] = []
                prev_match_ok = True
                for idx, item in enumerate(prev_matches):
                    if (
                        not isinstance(item, dict)
                        or not _nonempty_str(item.get("treatment_store_id"))
                        or not _nonempty_str(item.get("control_store_id"))
                    ):
                        prev_scope_errors.append(f"matched_controls[{idx}]={item!r} (invalid entry)")
                        prev_match_ok = False
                        continue
                    t_store = item["treatment_store_id"].strip()
                    c_store = item["control_store_id"].strip()
                    if auth_treatment is not None and t_store not in set(auth_treatment):
                        prev_scope_errors.append(
                            f"matched_controls[{idx}].treatment_store_id={t_store!r} "
                            f"(not in authorized treatment {auth_treatment!r})"
                        )
                        prev_match_ok = False
                    if auth_controls is not None and c_store not in set(auth_controls):
                        prev_scope_errors.append(
                            f"matched_controls[{idx}].control_store_id={c_store!r} "
                            f"(not in authorized candidate controls {auth_controls!r})"
                        )
                        prev_match_ok = False
                    parsed_prev_matches.append(
                        {"treatment_store_id": t_store, "control_store_id": c_store}
                    )
                if prev_match_ok and prev_controls is not None:
                    match_control_ids = [item["control_store_id"] for item in parsed_prev_matches]
                    if match_control_ids != prev_controls:
                        prev_scope_errors.append(
                            f"matched_controls controls={match_control_ids!r} "
                            f"(expected {prev_controls!r})"
                        )
            if not isinstance(prev_card, dict):
                prev_scope_errors.append(f"report_card={prev_card!r} (expected object)")
            else:
                card_treatment = _nonempty_string_list(prev_card.get("treatmentStores"))
                card_controls = _nonempty_string_list(prev_card.get("controlStores"))
                if card_treatment is None:
                    prev_scope_errors.append(
                        f"report_card.treatmentStores={prev_card.get('treatmentStores')!r} "
                        "(expected non-empty string list)"
                    )
                elif auth_treatment is not None and card_treatment != auth_treatment:
                    prev_scope_errors.append(
                        f"report_card.treatmentStores={card_treatment!r} "
                        f"(expected {auth_treatment!r})"
                    )
                if card_controls is None:
                    prev_scope_errors.append(
                        f"report_card.controlStores={prev_card.get('controlStores')!r} "
                        "(expected non-empty string list)"
                    )
                elif auth_controls is not None and not (set(card_controls) <= set(auth_controls)):
                    prev_scope_errors.append(
                        f"report_card.controlStores={card_controls!r} "
                        f"(expected non-empty subset of {auth_controls!r})"
                    )
                elif prev_controls is not None and card_controls != prev_controls:
                    prev_scope_errors.append(
                        f"report_card.controlStores={card_controls!r} "
                        f"(expected {prev_controls!r})"
                    )
            if not self.result.check(
                not prev_scope_errors,
                "read:read_adlift_report:treatment_scope",
                "valid" if not prev_scope_errors else "; ".join(prev_scope_errors),
                "scope-authorization",
            ):
                return None
            self.result.captured["previous_treatment_store_ids"] = prev_treatment
            self.result.captured["previous_control_store_ids"] = prev_controls
        if self.spec.journey_id == "governance":
            approval = _as_dict(dig(payload, self.path_of("approvals[id={record.approval_id}]")))
            raw_entity_ref = approval.get("entityRef")
            if "entityRef" in approval and raw_entity_ref is not None and not _nonempty_str(raw_entity_ref):
                self.result.check(
                    False,
                    "read:governance_entity_ref",
                    "approvals entityRef must be a non-empty string or null",
                    "business-data",
                )
                return None
            self.captured["governance_entity_ref"] = (
                raw_entity_ref.strip()
                if _nonempty_str(raw_entity_ref)
                else self.scope.records["approval_id"]
            )
            self.result.captured["governance_entity_ref"] = self.captured["governance_entity_ref"]
        if self.spec.journey_id == "operations":
            owner_response, owner_correlation = extra_responses["read_foreign_issue"]
            self._foreign_issue = copy.deepcopy(_as_dict(owner_response.payload.get("issue")))
            self._foreign_issue_view = foreign_issue_view(owner_response, owner_correlation)
            foreign_problems = foreign_issue_view_problems(
                self._foreign_issue_view,
                foreign=self.scope.foreign,
                foreign_tenant_id=self.scope.foreign_tenant_id,
            )
            if not self.result.check(
                not foreign_problems,
                "read:foreign_issue_binding",
                "bound" if not foreign_problems else f"mismatched={foreign_problems}",
                "business-data",
            ):
                return None
            write = _as_dict(self.scope.writes.get("transition"))
            action, body = str(write.get("action")), _as_dict(write.get("body"))
            if "storeId" in body:
                captured_store = self.captured.get("issue_store_id")
                if not self.result.check(
                    _nonempty_str(body.get("storeId"))
                    and _nonempty_str(captured_store)
                    and body.get("storeId") == captured_store,
                    "read:transition_store_binding",
                    f"writes.transition.body.storeId={body.get('storeId')!r} "
                    f"(expected {captured_store!r})",
                    "scope-authorization",
                ):
                    return None
            state = _as_dict(self.identity(payload)).get("state", {})
            issue = _as_dict(payload.get("issue"))
            if not self.result.check(
                operations_transition_admissible(
                    state,
                    action,
                    body,
                    issue_id=self.scope.records.get("issue_id"),
                    store_id=self.captured.get("issue_store_id"),
                )
                # The owner starts a history that is missing, never one that is null.
                and not any(
                    key in issue and issue[key] is None
                    for key in ("workflowRecords", "outcomeReviews", "replyReviews")
                ),
                "read:transition_admission", "authorized transition needs an admissible, non-noop business outcome", "business-data",
            ):
                return None
        if self.spec.journey_id == "growth":
            write = _as_dict(self.scope.writes.get("price_action"))
            price_act = str(write.get("action") or "")
            price_body = _as_dict(write.get("body"))
            transition = priceops_expected_transition(price_act, price_body.get("decision"))
            status = payload.get("status")
            if not self.result.check(
                transition is not None
                and isinstance(status, str)
                and status in transition[0]
                and isinstance(payload.get("status_history"), list)
                and _priceops_items_valid(payload.get("items")),
                "read:price_action_admission",
                "authorized price_action needs an admissible initial plan status, items and status_history",
                "business-data",
            ):
                return None
            if not self.result.check(
                isinstance(payload.get("approvals"), list)
                and (
                    price_act != "approve"
                    or priceops_separation_ok(
                        price_body.get("decision"),
                        payload.get("created_by"),
                        self.scope.account_ids.get("primary"),
                    )
                ),
                "read:price_action_separation",
                f"created_by={payload.get('created_by')!r} approvals must be served, and an approval "
                "needs a verified plan creator other than the approver",
                "named-approval",
            ):
                return None
            if not self.result.check(
                priceops_trail_ok(payload, plan_id=self.scope.records.get("plan_id")),
                "read:price_action_trail",
                f"{price_act} needs a status reached by the plan's own moves, each decision with "
                "its one ApprovalRecord by an account other than the plan creator",
                "named-approval",
            ):
                return None
            if not self.result.check(
                priceops_held_optimization_ok(
                    payload,
                    action=price_act,
                    decision=price_body.get("decision"),
                    plan_id=self.scope.records.get("plan_id"),
                ),
                "read:price_action_optimization",
                f"{price_act} needs the plan's current production optimization for the same "
                "plan, items, stores and source snapshots",
                "business-data",
            ):
                return None
        if self.spec.journey_id == "governance":
            unreadable = [
                key
                for key in ("decisions", "auditRows")
                if not _object_rows(payload.get(key))
            ]
            exports_resp, exports_corr = extra_responses.get(
                "read_evidence_exports", (None, "")
            )
            sources_resp, sources_corr = extra_responses.get(
                "read_evidence_sources", (None, "")
            )
            ledger_resp, ledger_corr = extra_responses.get(
                "read_evidence_ledger", (None, "")
            )
            op_packages_resp, op_packages_corr = extra_responses.get(
                "read_operator_evidence_packages", (None, "")
            )
            foreign_exports_resp, foreign_exports_corr = extra_responses.get(
                "read_foreign_evidence_exports", (None, "")
            )
            foreign_sources_resp, foreign_sources_corr = extra_responses.get(
                "read_foreign_evidence_sources", (None, "")
            )
            foreign_ledger_resp, foreign_ledger_corr = extra_responses.get(
                "read_foreign_evidence_ledger", (None, "")
            )
            foreign_op_packages_resp, foreign_op_packages_corr = extra_responses.get(
                "read_foreign_operator_evidence_packages", (None, "")
            )
            exports_payload = (
                exports_resp.payload if exports_resp is not None and not exports_resp.failed else {}
            )
            sources_payload = (
                sources_resp.payload if sources_resp is not None and not sources_resp.failed else {}
            )
            ledger_payload = (
                ledger_resp.payload if ledger_resp is not None and not ledger_resp.failed else {}
            )
            op_packages_payload = (
                op_packages_resp.payload
                if op_packages_resp is not None and not op_packages_resp.failed
                else {}
            )
            foreign_exports_payload = (
                foreign_exports_resp.payload
                if foreign_exports_resp is not None and not foreign_exports_resp.failed
                else {}
            )
            foreign_sources_payload = (
                foreign_sources_resp.payload
                if foreign_sources_resp is not None and not foreign_sources_resp.failed
                else {}
            )
            foreign_ledger_payload = (
                foreign_ledger_resp.payload
                if foreign_ledger_resp is not None and not foreign_ledger_resp.failed
                else {}
            )
            foreign_op_packages_payload = (
                foreign_op_packages_resp.payload
                if foreign_op_packages_resp is not None and not foreign_op_packages_resp.failed
                else {}
            )
            exports_rows = exports_payload.get("exports")
            sources_rows = sources_payload.get("sources")
            op_packages_rows = op_packages_payload.get("items")
            foreign_exports_rows = foreign_exports_payload.get("exports")
            foreign_sources_rows = foreign_sources_payload.get("sources")
            foreign_op_packages_rows = foreign_op_packages_payload.get("items")
            expected_export = governance_export_outcome(
                _as_dict(_as_dict(self.scope.writes.get("export_evidence_package")).get("body")),
                decision_id=self.scope.records.get("evidence_decision_id"),
            )
            target_decision_id = self.scope.records.get("evidence_decision_id")
            foreign_decision_id = self.scope.foreign.get("evidence_decision_id")
            tenant_bad = (
                _payload_tenant_mismatch(sources_payload, self.scope.tenant_id)
                or _payload_tenant_mismatch(ledger_payload, self.scope.tenant_id)
                or _payload_tenant_mismatch(foreign_sources_payload, self.scope.foreign_tenant_id)
                or _payload_tenant_mismatch(foreign_ledger_payload, self.scope.foreign_tenant_id)
            )
            history_errors: list[str] = []
            home_exports_eval = evaluate_governance_export_history(
                exports_rows,
                operator_format=False,
                tenant_id=self.scope.tenant_id,
                forbidden_decision_id=foreign_decision_id,
                opposite_tenant_histories=[
                    (foreign_exports_rows, False),
                    (foreign_op_packages_rows, True),
                ],
                payload=exports_payload,
                status=None if exports_resp is None else exports_resp.status,
                failed=exports_resp is None or exports_resp.failed,
                default_dependency="business-data",
                label="preflight_home_canonical",
            )
            home_op_eval = evaluate_governance_export_history(
                op_packages_rows,
                operator_format=True,
                tenant_id=self.scope.tenant_id,
                forbidden_decision_id=foreign_decision_id,
                expected_actor=self.scope.account_ids.get("exporter"),
                opposite_tenant_histories=[
                    (foreign_exports_rows, False),
                    (foreign_op_packages_rows, True),
                ],
                payload=op_packages_payload,
                status=None if op_packages_resp is None else op_packages_resp.status,
                failed=op_packages_resp is None or op_packages_resp.failed,
                expected_correlation_id=op_packages_corr,
                prev_sequence_rows=exports_rows if _object_rows(exports_rows) else None,
                prev_sequence_operator=False,
                default_dependency="business-data",
                label="preflight_home_operator",
            )
            foreign_exports_eval = evaluate_governance_export_history(
                foreign_exports_rows,
                operator_format=False,
                tenant_id=self.scope.foreign_tenant_id,
                forbidden_decision_id=target_decision_id,
                opposite_tenant_histories=[
                    (exports_rows, False),
                    (op_packages_rows, True),
                ],
                payload=foreign_exports_payload,
                status=None if foreign_exports_resp is None else foreign_exports_resp.status,
                failed=foreign_exports_resp is None or foreign_exports_resp.failed,
                default_dependency="business-data",
                label="preflight_foreign_canonical",
            )
            foreign_op_eval = evaluate_governance_export_history(
                foreign_op_packages_rows,
                operator_format=True,
                tenant_id=self.scope.foreign_tenant_id,
                forbidden_decision_id=target_decision_id,
                expected_actor=self.scope.account_ids.get("foreign_exporter"),
                opposite_tenant_histories=[
                    (exports_rows, False),
                    (op_packages_rows, True),
                ],
                payload=foreign_op_packages_payload,
                status=None if foreign_op_packages_resp is None else foreign_op_packages_resp.status,
                failed=foreign_op_packages_resp is None or foreign_op_packages_resp.failed,
                expected_correlation_id=foreign_op_packages_corr,
                prev_sequence_rows=(
                    foreign_exports_rows if _object_rows(foreign_exports_rows) else None
                ),
                prev_sequence_operator=False,
                default_dependency="business-data",
                label="preflight_foreign_operator",
            )
            history_evals = (
                home_exports_eval,
                home_op_eval,
                foreign_exports_eval,
                foreign_op_eval,
            )
            tenant_bad = tenant_bad or any(ev.tenant_bad for ev in history_evals)
            home_has_foreign_decision = (
                home_exports_eval.foreign_decision or home_op_eval.foreign_decision
            )
            foreign_has_home_decision = (
                foreign_exports_eval.foreign_decision or foreign_op_eval.foreign_decision
            )
            cross_tenant_export_id_overlap = any(ev.shared_export_id for ev in history_evals)
            preflight_forbidden_keys = any(
                bool(_forbidden_keys(p))
                for p in (
                    sources_payload,
                    foreign_sources_payload,
                    ledger_payload,
                    foreign_ledger_payload,
                )
            )
            preflight_unapproved_keys = any(ev.unapproved_fields for ev in history_evals)
            if unreadable:
                history_errors.append(
                    f"history the new decision must be told apart from is unreadable: {unreadable}"
                )
            if tenant_bad:
                history_errors.append("canonical evidence response carries a foreign tenant")
            if home_has_foreign_decision:
                history_errors.append("foreign decision export visible in home evidence history")
            if foreign_has_home_decision:
                history_errors.append("home decision export visible in foreign evidence history")
            if cross_tenant_export_id_overlap:
                history_errors.append("home and foreign evidence histories share an export_id")
            if preflight_forbidden_keys:
                history_errors.append(
                    "governance preflight response carries forbidden receipt keys"
                )
            for ev in history_evals:
                history_errors.extend(ev.reasons)
            if sources_payload.get("supported_modules") != ["SiteScore"]:
                history_errors.append("evidence sources supported_modules must be ['SiteScore']")
            if sources_payload.get("supported_sections") != ["decision_log", "audit"]:
                history_errors.append(
                    "evidence sources supported_sections must be ['decision_log', 'audit']"
                )
            if foreign_sources_payload.get("supported_modules") != ["SiteScore"]:
                history_errors.append(
                    "foreign evidence sources supported_modules must be ['SiteScore']"
                )
            if foreign_sources_payload.get("supported_sections") != ["decision_log", "audit"]:
                history_errors.append(
                    "foreign evidence sources supported_sections must be ['decision_log', 'audit']"
                )
            matched_sources: list[dict[str, Any]] = []
            if not _object_rows(sources_rows):
                history_errors.append("evidence sources must be an array of objects")
            else:
                if foreign_decision_id and any(
                    row.get("decision_id") == foreign_decision_id for row in sources_rows
                ):
                    history_errors.append("foreign decision visible in home evidence sources")
                matched_sources = [
                    row for row in sources_rows if row.get("decision_id") == target_decision_id
                ]
                if len(matched_sources) != 1:
                    history_errors.append(
                        f"expected exactly 1 canonical source for decision_id={target_decision_id!r}, got {len(matched_sources)}"
                    )
                else:
                    src = matched_sources[0]
                    src_version = src.get("decision_version")
                    if type(src_version) is not int or src_version < 1:
                        history_errors.append("source decision_version invalid")
                    elif src_version != expected_export.get("expected_decision_version"):
                        history_errors.append(
                            "source decision_version does not match expected_decision_version"
                        )
                    if not _nonempty_str(src.get("candidate_id")):
                        history_errors.append("source candidate_id missing")
                    if not isinstance(src.get("source_digest"), str) or not HEX64_PATTERN.fullmatch(
                        src["source_digest"]
                    ):
                        history_errors.append("source source_digest must be 64 lowercase hex")
                    p_start = _parse_iso_datetime(src.get("period_start"))
                    p_end = _parse_iso_datetime(src.get("period_end"))
                    req_from = _parse_iso_datetime(expected_export.get("from_time"))
                    req_to = _parse_iso_datetime(expected_export.get("to_time"))
                    if (
                        p_start is None
                        or p_end is None
                        or req_from is None
                        or req_to is None
                        or not (req_from <= p_start <= p_end <= req_to)
                    ):
                        history_errors.append(
                            "source period must lie within requested [from_time, to_time]"
                        )
            matched_foreign_sources: list[dict[str, Any]] = []
            if not _object_rows(foreign_sources_rows):
                history_errors.append("foreign evidence sources must be an array of objects")
            else:
                if target_decision_id and any(
                    row.get("decision_id") == target_decision_id for row in foreign_sources_rows
                ):
                    history_errors.append("home decision visible in foreign evidence sources")
                matched_foreign_sources = [
                    row
                    for row in foreign_sources_rows
                    if row.get("decision_id") == foreign_decision_id
                ]
                if len(matched_foreign_sources) != 1:
                    history_errors.append(
                        f"expected exactly 1 foreign canonical source for decision_id={foreign_decision_id!r}, got {len(matched_foreign_sources)}"
                    )
                else:
                    fsrc = matched_foreign_sources[0]
                    if not _nonempty_str(fsrc.get("candidate_id")):
                        history_errors.append("foreign source candidate_id missing")
                    if type(fsrc.get("decision_version")) is not int or fsrc["decision_version"] < 1:
                        history_errors.append("foreign source decision_version invalid")
                    if not isinstance(fsrc.get("source_digest"), str) or not HEX64_PATTERN.fullmatch(
                        fsrc["source_digest"]
                    ):
                        history_errors.append("foreign source source_digest must be 64 lowercase hex")
                    fp_start = _parse_iso_datetime(fsrc.get("period_start"))
                    fp_end = _parse_iso_datetime(fsrc.get("period_end"))
                    if fp_start is None or fp_end is None or fp_start > fp_end:
                        history_errors.append("foreign source period_start/period_end invalid")
            home_ledger_count = ledger_payload.get("tenant_retained_count")
            home_ledger_digest = ledger_payload.get("tenant_retained_digest")
            home_ledger_coverage = ledger_payload.get("observer_coverage")
            home_coverage_problems = _ledger_observer_coverage_problems(
                home_ledger_coverage, label="home-ledger"
            )
            if (
                _canonical_uuid(ledger_payload.get("tenant_id")) != self.scope.tenant_id
                or type(home_ledger_count) is not int
                or home_ledger_count < 0
                or not isinstance(home_ledger_digest, str)
                or not HEX64_PATTERN.fullmatch(home_ledger_digest)
            ):
                history_errors.append("home retained evidence ledger invalid")
            if home_coverage_problems:
                history_errors.extend(home_coverage_problems)
            foreign_ledger_count = foreign_ledger_payload.get("tenant_retained_count")
            foreign_ledger_digest = foreign_ledger_payload.get("tenant_retained_digest")
            foreign_ledger_coverage = foreign_ledger_payload.get("observer_coverage")
            foreign_coverage_problems = _ledger_observer_coverage_problems(
                foreign_ledger_coverage, label="foreign-ledger"
            )
            if (
                _canonical_uuid(foreign_ledger_payload.get("tenant_id"))
                != self.scope.foreign_tenant_id
                or type(foreign_ledger_count) is not int
                or foreign_ledger_count < 0
                or not isinstance(foreign_ledger_digest, str)
                or not HEX64_PATTERN.fullmatch(foreign_ledger_digest)
            ):
                history_errors.append("foreign retained evidence ledger invalid")
            if foreign_coverage_problems:
                history_errors.extend(foreign_coverage_problems)
            source_cross_tenant = (
                bool(
                    _object_rows(sources_rows)
                    and foreign_decision_id
                    and any(row.get("decision_id") == foreign_decision_id for row in sources_rows)
                )
                or bool(
                    _object_rows(foreign_sources_rows)
                    and target_decision_id
                    and any(
                        row.get("decision_id") == target_decision_id
                        for row in foreign_sources_rows
                    )
                )
            )
            history_dep = (
                "tenant-isolation"
                if (
                    tenant_bad
                    or home_has_foreign_decision
                    or foreign_has_home_decision
                    or cross_tenant_export_id_overlap
                    or source_cross_tenant
                )
                else (
                    "data-binding"
                    if (
                        preflight_forbidden_keys
                        or preflight_unapproved_keys
                        or any(ev.dependency == "data-binding" for ev in history_evals)
                    )
                    else (
                        "scope-authorization"
                        if (home_coverage_problems or foreign_coverage_problems)
                        else "business-data"
                    )
                )
            )
            if not self.result.check(
                not history_errors,
                "read:governance_history",
                "complete" if not history_errors else "; ".join(history_errors),
                history_dep,
            ):
                return None
            src_row = matched_sources[0]
            fsrc_row = matched_foreign_sources[0]
            self.result.captured["exporter_read"] = {
                "correlation_id": exports_corr,
                "count": len(exports_rows),
                "exports": copy.deepcopy(exports_rows),
                "sources_correlation_id": sources_corr,
                "decision_id": src_row["decision_id"],
                "decision_version": src_row["decision_version"],
                "candidate_id": src_row["candidate_id"],
                "source_digest": src_row["source_digest"],
                "ledger_correlation_id": ledger_corr,
                "tenant_retained_count": home_ledger_count,
                "tenant_retained_digest": home_ledger_digest,
                "observer_coverage": copy.deepcopy(home_ledger_coverage),
                "operator_packages_correlation_id": home_op_eval.verified_correlation_id,
                "operator_packages": copy.deepcopy(op_packages_rows),
                "operator_packages_count": home_op_eval.verified_count,
            }
            self.result.captured["foreign_exporter_read"] = {
                "correlation_id": foreign_exports_corr,
                "count": len(foreign_exports_rows),
                "exports": copy.deepcopy(foreign_exports_rows),
                "sources_correlation_id": foreign_sources_corr,
                "decision_id": fsrc_row["decision_id"],
                "decision_version": fsrc_row["decision_version"],
                "candidate_id": fsrc_row["candidate_id"],
                "period_start": fsrc_row["period_start"],
                "period_end": fsrc_row["period_end"],
                "source_digest": fsrc_row["source_digest"],
                "ledger_correlation_id": foreign_ledger_corr,
                "tenant_retained_count": foreign_ledger_count,
                "tenant_retained_digest": foreign_ledger_digest,
                "observer_coverage": copy.deepcopy(foreign_ledger_coverage),
                "operator_packages_correlation_id": foreign_op_eval.verified_correlation_id,
                "operator_packages": copy.deepcopy(foreign_op_packages_rows),
                "operator_packages_count": foreign_op_eval.verified_count,
            }
            self._latest_home_exports = copy.deepcopy(exports_rows)
            self._latest_home_op_packages = copy.deepcopy(op_packages_rows)
            self._latest_foreign_exports = copy.deepcopy(foreign_exports_rows)
            self._latest_foreign_op_packages = copy.deepcopy(foreign_op_packages_rows)
        if self.spec.journey_id == "expansion" and not self.result.check(
            netplan_disclosure_ready(payload, self.scope.records, self.scope.tenant_id),
            "preflight:existing_disclosure_prerequisite",
            "existing server-owned policy/solve/action disclosure acknowledgement must be verifiably ready before any mutation or trigger",
            "named-approval",
        ):
            return None
        if self.spec.journey_id == "expansion":
            time_problems = _netplan_prior_solve_time_problems(
                before_solved_at=dig(payload, "solve.solved_at"),
                previous_completed_at=self.captured.get("previous_solve_completed_at"),
            )
            if not self.result.check(
                not time_problems,
                "read:prior_solve_time",
                "comparable" if not time_problems else "; ".join(time_problems),
                "business-data",
            ):
                return None
            self.result.captured["disclosure_checked_at_before"] = dig(payload, "approval_disclosure_readiness.checked_at")
            if self.captured.get("previous_solve_completed_at") is not None:
                self.result.captured["previous_solve_completed_at"] = self.captured.get(
                    "previous_solve_completed_at"
                )
        if self.spec.journey_id == "expansion" and not self.result.check(
            netplan_draft_admissible(payload, self.scope.records.get("rebalance_store_id"))
            and self.captured.get("rebalance_scenario_ids") == [self.scope.records.get("scenario_id")],
            "read:operator_solve_binding", "operator solve must uniquely target the authorized draft/store",
            "business-data",
        ):
            return None
        return payload

    def _operations_store_mismatch(
        self, payload: Mapping[str, Any], *, require_captured: bool
    ) -> str | None:
        served_store = dig(payload, "issue.storeId")
        captured_store = self.captured.get("issue_store_id")
        expected_store = (
            captured_store
            if require_captured or _nonempty_str(captured_store)
            else self.scope.records.get("store_id")
        )
        if not _nonempty_str(served_store):
            return f"issue.storeId={served_store!r} (expected non-empty string)"
        if require_captured and not _nonempty_str(expected_store):
            return "issue.storeId=<missing captured store_id>"
        if _nonempty_str(expected_store) and served_store != expected_store:
            return f"issue.storeId={served_store!r} (expected {expected_store!r})"
        return None

    def bind_record(
        self,
        payload: Mapping[str, Any],
        *,
        stage: str = "read",
        step_name: str | None = None,
    ) -> bool:
        """The served record must be the authorized record, in the authorized tenant."""

        name = step_name or self.spec.read.name
        is_readback = stage == "readback"
        record_dep = "durable-readback" if is_readback else "business-data"
        scope_dep = "tenant-isolation" if is_readback else "business-data"
        tenant_dep = "tenant-isolation" if is_readback else "scope-authorization"
        if self.spec.record_key:
            served = dig(payload, self.path_of(self.spec.record_id_path))
            wanted = self.scope.records.get(self.spec.record_key, "")
            if not self.result.check(
                _nonempty_str(served) and served == wanted,
                f"{stage}:{name}:record_binding",
                f"{self.spec.record_id_path}={served!r} authorized={wanted!r}",
                record_dep,
            ):
                return False
        mismatched = self._mismatches(payload, self.spec.record_bindings)
        if self.spec.journey_id == "operations":
            store_error = self._operations_store_mismatch(payload, require_captured=is_readback)
            if store_error is not None:
                mismatched.append(store_error)
        if self.spec.journey_id == "franchise" and not _franchise_reports_in_scope(
            payload.get("reports"),
            store_id=self.scope.records.get("store_id"),
            subject_id=self.scope.account_ids.get("primary"),
        ):
            mismatched.append("reports contain foreign storeId or subjectId outside authorized scope")
        if not self.result.check(
            not mismatched,
            f"{stage}:{name}:scope_binding",
            "bound" if not mismatched else f"mismatched={mismatched}",
            scope_dep,
        ):
            return False
        for path in self.spec.tenant_paths:
            raw = dig(payload, self.path_of(path))
            served_tenant = _canonical_uuid(raw)
            if not self.result.check(
                served_tenant is not None and served_tenant == self.scope.tenant_id,
                f"{stage}:{name}:tenant_binding",
                f"{path}={raw!r} authorizedTenant={self.scope.tenant_id}",
                tenant_dep,
            ):
                return False
        return True

    def _is_bound_record(self, payload: Mapping[str, Any]) -> bool:
        if self.spec.record_key:
            served = dig(payload, self.path_of(self.spec.record_id_path))
            wanted = self.scope.records.get(self.spec.record_key, "")
            if not (_nonempty_str(served) and served == wanted):
                return False
        if self._mismatches(payload, self.spec.record_bindings):
            return False
        if (
            self.spec.journey_id == "operations"
            and self._operations_store_mismatch(payload, require_captured=True) is not None
        ):
            return False
        if self.spec.journey_id == "franchise" and not _franchise_reports_in_scope(
            payload.get("reports"),
            store_id=self.scope.records.get("store_id"),
            subject_id=self.scope.account_ids.get("primary"),
        ):
            return False
        for path in self.spec.tenant_paths:
            served_tenant = _canonical_uuid(dig(payload, self.path_of(path)))
            if served_tenant is None or served_tenant != self.scope.tenant_id:
                return False
        return True

    def audit_events(
        self, actor: str, correlation_id: str
    ) -> tuple[Response, list[dict[str, Any]]]:
        path = f"{AUDIT_EVENTS_PATH}?{urllib.parse.urlencode({'correlation_id': correlation_id})}"
        response, _ = self.send(Step("audit_events", "GET", path, actor=actor), label="audit")
        if response.failed or response.status != 200:
            return response, []
        events = response.payload.get("events")
        rows = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
        return response, [row for row in rows if row.get("correlation_id") == correlation_id]

    def authorization_event(
        self, actor: str, correlation_id: str, expected: tuple[str, str]
    ) -> dict[str, Any] | None:
        """The served RBAC decision (``security.authorization`` allow) for a request.

        It is the API's own record of the authenticated principal's tenant and
        of the grant that admitted the request -- not the role the scope
        expects the account to hold. ``expected`` is the action and resource
        that request needed: an allow for anything else grants nothing here.
        """

        _, events = self.audit_events(actor, correlation_id)
        for event in events:
            outcome = _event_outcome(event)
            if (
                event.get("event_type") == SECURITY_EVENT_TYPE
                and outcome == "allow"
                and _present(event.get("event_id"))
                and decision_authorizes(event.get("action"), event.get("resource"), expected)
            ):
                metadata = _as_dict(event.get("metadata"))
                tenant = metadata.get("tenant_id")
                return {
                    "correlation_id": correlation_id,
                    "event_id": event.get("event_id"),
                    "outcome": outcome,
                    "action": event.get("action"),
                    "resource": event.get("resource"),
                    "decision_reason": metadata.get("reason"),
                    "policy_id": metadata.get("policy_id"),
                    "tenant_id": _canonical_uuid(tenant) or (str(tenant) if tenant else None),
                    "account_ref": event.get("actor"),
                }
        return None

    def prove_grants(self) -> bool:
        """Every acting account must be *served* a grant in the authorized tenant."""

        for slot in self.spec.granted_actors:
            correlation_id = self.grant_reads.get(slot)
            if correlation_id is None:
                response, correlation_id = self.send(
                    self.spec.read, actor=slot, label=f"grant-{slot}"
                )
                if not self.result.check(
                    not response.failed and response.status in self.spec.read.expect,
                    f"grant:{slot}_authorized_read",
                    _failure_detail(response, expected="200"),
                    "business-role",
                ):
                    return False
                if not self.bind_actor_view(slot, response.payload, correlation_id):
                    return False
            expected = expected_authorization(grant_step(self.spec, slot))
            evidence = self.authorization_event(slot, correlation_id, expected)
            if not self.result.check(
                evidence is not None,
                f"grant:{slot}_served_decision",
                (
                    "allow decision served"
                    if evidence is not None
                    else f"no {SECURITY_EVENT_TYPE} allow of {' '.join(expected)} "
                    f"for correlation {correlation_id}"
                ),
                "business-role",
            ):
                return False
            assert evidence is not None
            expected_slot_tenant = _slot_expected_tenant(
                self.scope.tenant_id, self.scope.foreign_tenant_id, slot
            )
            if not self.result.check(
                evidence["tenant_id"] == expected_slot_tenant
                and evidence["account_ref"] == self.scope.account_ids.get(slot),
                f"grant:{slot}_tenant_binding",
                f"servedTenant={evidence['tenant_id']!r} authorizedTenant={expected_slot_tenant}",
                "scope-authorization",
            ):
                return False
            self.result.grants[slot] = evidence
        # A replayed decision proves no second grant: refuse it here, while no
        # write has left, not only in the audit that follows the writes.
        return self.result.check(
            self.evidence_is_distinct(),
            "grant:distinct_evidence",
            "each actor's grant needs its own correlation and authorization event, "
            "neither of them used by another actor or an earlier journey",
            "business-role",
        )

    def bind_actor_view(
        self, slot: str, payload: Mapping[str, Any], correlation_id: str, *, stage: str = "read"
    ) -> bool:
        """``slot`` must itself be served the bound record the primary was served."""

        step = self.spec.readback if stage == "readback" else self.spec.read
        name = f"{slot}_{step.name}"
        markers = find_surrogate_values(payload)
        if self.spec.journey_id == "expansion":
            markers.extend(find_netplan_simulated_lease_markers(payload))
        if not self.result.check(
            not markers,
            f"{stage}:{name}:live",
            "none" if not markers else f"surrogatePaths={markers[:5]}",
            "data-binding",
        ) or not self.bind_record(payload, stage=stage, step_name=name):
            return False
        view = self.identity(payload)
        self.result.captured[f"{slot}_{stage}"] = {
            "correlation_id": correlation_id,
            "tenant_id": _canonical_uuid(dig(payload, self.path_of(self.spec.tenant_paths[0]))),
            "identity": view,
        }
        expected = self.result.after if stage == "readback" else self.result.before
        return self.result.check(
            view is not None and _same_json(view, expected),
            f"{stage}:{name}:same_record",
            f"{slot} and primary must be served one and the same record state",
            "durable-readback" if stage == "readback" else "business-data",
        )

    def evidence_identities(self) -> list[tuple[str, Any]]:
        """Every id the evidence held so far rests on, a still unsaved export's included."""

        entry = self.result.as_dict(str)
        entry["captured"].update(self._pending_export_captured)
        if self._pending_export_audit_ref is not None:
            entry["audit_refs"].append(self._pending_export_audit_ref)
        return audit_identities(entry)

    def evidence_is_distinct(self) -> bool:
        """The evidence held so far reuses no id, nor an earlier journey's."""

        return identities_distinct(self.evidence_identities(), self.earlier_identities)

    def approver_readback(self) -> bool:
        """The approver must read back the approval this account just wrote."""

        if "approver" not in self.spec.granted_actors:
            return True
        response, correlation_id = self.send(
            self.spec.readback, actor="approver", label="approver-readback"
        )
        if not self.result.check(
            not response.failed and response.status == 200,
            f"readback:approver_{self.spec.readback.name}",
            _failure_detail(response, expected="200"),
            "durable-readback",
        ) or not self.bind_actor_view(
            "approver", response.payload, correlation_id, stage="readback"
        ):
            return False
        evidence = self.authorization_event(
            "approver", correlation_id, expected_authorization(self.spec.readback)
        )
        self.result.captured["approver_readback"]["served_decision"] = evidence
        return self.result.check(
            evidence is not None
            and evidence["tenant_id"] == self.scope.tenant_id
            and evidence["account_ref"] == self.scope.account_ids.get("approver")
            and self.evidence_is_distinct(),
            "readback:approver_served_decision",
            f"the allow decision for {correlation_id} must name the approver, the tenant and "
            f"this read ({' '.join(expected_authorization(self.spec.readback))}), "
            "and be neither an earlier read's decision nor a write's",
            "durable-readback",
        )

    def exporter_readback(self) -> bool:
        """The independent exporter must read back the new canonical export in its tenant."""

        if "exporter" not in self.spec.granted_actors:
            return True
        read_step = grant_step(self.spec, "exporter")
        response, correlation_id = self.send(
            read_step, actor="exporter", label="exporter-readback"
        )
        payload = response.payload if not response.failed else {}
        exports = payload.get("exports")
        before_home = _as_dict(self.result.captured.get("exporter_read"))
        before_exports = before_home.get("exports")
        before_op_packages = before_home.get("operator_packages")
        before_foreign = _as_dict(self.result.captured.get("foreign_exporter_read"))
        export_id = self._pending_export_captured.get("evidence_export_id")
        decision_id = self.scope.records.get("evidence_decision_id")
        foreign_decision_id = self.scope.foreign.get("evidence_decision_id")
        export_package = _as_dict(self._pending_export_reply.get("package"))
        prev_home_exports = getattr(self, "_latest_home_exports", before_exports)
        prev_home_op_packages = getattr(self, "_latest_home_op_packages", before_op_packages)
        prev_foreign_exports = getattr(
            self, "_latest_foreign_exports", before_foreign.get("exports")
        )
        prev_foreign_op_packages = getattr(
            self, "_latest_foreign_op_packages", before_foreign.get("operator_packages")
        )
        canonical_eval = evaluate_governance_export_history(
            exports,
            operator_format=False,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
            ],
            payload=payload,
            status=response.status,
            failed=response.failed,
            baseline_rows=before_exports,
            prev_same_format_rows=prev_home_exports,
            prev_sequence_rows=prev_home_op_packages,
            prev_sequence_operator=True,
            expected_new_export=export_package,
            default_dependency="durable-readback",
            label="readback_home_canonical",
        )
        if not self.result.check(
            canonical_eval.ok,
            "readback:exporter_evidence_exports",
            (
                f"one new export count={len(exports)}"
                if canonical_eval.ok
                else _failure_detail(response, expected="200 matching new canonical export")
                + (" foreignDecision=True" if canonical_eval.foreign_decision else "")
                + (" sharedExportId=True" if canonical_eval.shared_export_id else "")
                + (" unapprovedFields=True" if canonical_eval.unapproved_fields else "")
                + f" reasons={'; '.join(canonical_eval.reasons)}"
            ),
            canonical_eval.dependency,
        ):
            return False
        evidence = self.authorization_event(
            "exporter", correlation_id, expected_authorization(read_step)
        )
        export_corr = self.result.correlation_ids.get("export_evidence_package", "")
        home_ledger, home_ledger_reasons = self._verify_retained_ledger_state(
            export_corr,
            observer_slot="exporter",
            expected_tenant_id=self.scope.tenant_id,
            expected_match_count=1,
            expected_export_ids=[export_id],
            expected_retained_count=int(before_home.get("tenant_retained_count", -1)) + 1,
            forbid_digest=before_home.get("tenant_retained_digest"),
            label="export-readback-home-ledger",
        )
        foreign_ledger, foreign_ledger_reasons = self._verify_retained_ledger_state(
            export_corr,
            observer_slot="foreign_exporter",
            expected_tenant_id=self.scope.foreign_tenant_id,
            expected_match_count=0,
            expected_export_ids=[],
            expected_retained_count=before_foreign.get("tenant_retained_count"),
            expected_digest=before_foreign.get("tenant_retained_digest"),
            label="export-readback-foreign-ledger",
        )
        foreign_audit, foreign_audit_reasons = self._verify_foreign_tenant_no_export_audit(
            export_corr,
            label="export-readback-foreign-audit",
        )
        op_packages_resp, op_packages_corr = self.send(
            Step(
                "read_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="exporter",
            ),
            actor="exporter",
            label="exporter-operator-packages-readback",
        )
        op_packages_payload = op_packages_resp.payload if not op_packages_resp.failed else {}
        op_packages_rows = op_packages_payload.get("items")
        foreign_exports_resp, foreign_exports_corr = self.send(
            grant_step(self.spec, "foreign_exporter"),
            actor="foreign_exporter",
            label="exporter-readback-foreign-exports",
        )
        foreign_exports_payload = (
            foreign_exports_resp.payload if not foreign_exports_resp.failed else {}
        )
        foreign_exports_rows = foreign_exports_payload.get("exports")
        foreign_op_packages_resp, foreign_op_packages_corr = self.send(
            Step(
                "read_foreign_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="foreign_exporter",
            ),
            actor="foreign_exporter",
            label="exporter-readback-foreign-operator-packages",
        )
        foreign_op_packages_payload = (
            foreign_op_packages_resp.payload if not foreign_op_packages_resp.failed else {}
        )
        foreign_op_packages_rows = foreign_op_packages_payload.get("items")
        op_eval = evaluate_governance_export_history(
            op_packages_rows,
            operator_format=True,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=self.scope.account_ids.get("exporter"),
            opposite_tenant_histories=[
                (before_foreign.get("exports"), False),
                (before_foreign.get("operator_packages"), True),
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
                (foreign_exports_rows, False),
                (foreign_op_packages_rows, True),
            ],
            payload=op_packages_payload,
            status=op_packages_resp.status,
            failed=op_packages_resp.failed,
            expected_correlation_id=op_packages_corr,
            baseline_rows=before_op_packages,
            prev_same_format_rows=prev_home_op_packages,
            prev_sequence_rows=exports,
            prev_sequence_operator=False,
            expected_new_export=export_package,
            default_dependency="durable-readback",
            label="readback_home_operator",
        )
        foreign_exports_eval = evaluate_governance_export_history(
            foreign_exports_rows,
            operator_format=False,
            tenant_id=self.scope.foreign_tenant_id,
            forbidden_decision_id=decision_id,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (prev_home_exports, False),
                (prev_home_op_packages, True),
                (exports, False),
                (op_packages_rows, True),
            ],
            payload=foreign_exports_payload,
            status=foreign_exports_resp.status,
            failed=foreign_exports_resp.failed,
            baseline_rows=before_foreign.get("exports"),
            prev_same_format_rows=prev_foreign_exports,
            prev_sequence_rows=prev_foreign_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="readback_foreign_canonical",
        )
        foreign_op_eval = evaluate_governance_export_history(
            foreign_op_packages_rows,
            operator_format=True,
            tenant_id=self.scope.foreign_tenant_id,
            forbidden_decision_id=decision_id,
            expected_actor=self.scope.account_ids.get("foreign_exporter"),
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (prev_home_exports, False),
                (prev_home_op_packages, True),
                (exports, False),
                (op_packages_rows, True),
            ],
            payload=foreign_op_packages_payload,
            status=foreign_op_packages_resp.status,
            failed=foreign_op_packages_resp.failed,
            expected_correlation_id=foreign_op_packages_corr,
            baseline_rows=before_foreign.get("operator_packages"),
            prev_same_format_rows=prev_foreign_op_packages,
            prev_sequence_rows=(
                foreign_exports_rows if _object_rows(foreign_exports_rows) else None
            ),
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="readback_foreign_operator",
        )
        if foreign_exports_eval.ok:
            self._latest_foreign_exports = copy.deepcopy(foreign_exports_rows)
        if foreign_op_eval.ok:
            self._latest_foreign_op_packages = copy.deepcopy(foreign_op_packages_rows)
        op_reasons: list[str] = []
        if not op_eval.ok:
            op_reasons.append(
                f"operator_evidence_packages_readback_invalid(status={op_packages_resp.status})"
            )
            op_reasons.extend(op_eval.reasons)
        foreign_history_reasons: list[str] = []
        if not foreign_exports_eval.ok:
            foreign_history_reasons.extend(foreign_exports_eval.reasons)
        if not foreign_op_eval.ok:
            foreign_history_reasons.extend(foreign_op_eval.reasons)
        self._pending_export_captured["exporter_readback"] = {
            "correlation_id": correlation_id,
            "count": len(exports),
            "export_id": export_id,
            "exports": copy.deepcopy(exports),
            "served_decision": evidence,
            "home_ledger": home_ledger,
            "foreign_ledger": foreign_ledger,
            "foreign_audit": foreign_audit,
            "operator_packages_status": op_packages_resp.status,
            "operator_packages_correlation_id": op_eval.verified_correlation_id,
            "operator_packages_count": op_eval.verified_count,
            "operator_packages": (
                copy.deepcopy(op_packages_rows) if op_eval.ok else None
            ),
            "foreign_exports_status": foreign_exports_resp.status,
            "foreign_exports_correlation_id": foreign_exports_corr,
            "foreign_exports_count": (
                len(foreign_exports_rows) if foreign_exports_eval.ok else None
            ),
            "foreign_exports": (
                copy.deepcopy(foreign_exports_rows) if foreign_exports_eval.ok else None
            ),
            "foreign_operator_packages_status": foreign_op_packages_resp.status,
            "foreign_operator_packages_correlation_id": (
                foreign_op_eval.verified_correlation_id
            ),
            "foreign_operator_packages_count": foreign_op_eval.verified_count,
            "foreign_operator_packages": (
                copy.deepcopy(foreign_op_packages_rows) if foreign_op_eval.ok else None
            ),
        }
        wrong_tenant = evidence is not None and evidence["tenant_id"] != self.scope.tenant_id
        ledger_reasons = [
            *home_ledger_reasons,
            *foreign_ledger_reasons,
            *foreign_audit_reasons,
            *op_reasons,
            *foreign_history_reasons,
        ]
        failed_eval_deps = [
            ev.dependency
            for ev in (op_eval, foreign_exports_eval, foreign_op_eval)
            if not ev.ok
        ]
        readback_dep = (
            "tenant-isolation"
            if (
                wrong_tenant
                or "tenant-isolation" in failed_eval_deps
                or foreign_ledger_reasons
                or foreign_audit_reasons
            )
            else ("data-binding" if "data-binding" in failed_eval_deps else "durable-readback")
        )
        return self.result.check(
            evidence is not None
            and not wrong_tenant
            and evidence["account_ref"] == self.scope.account_ids.get("exporter")
            and not ledger_reasons
            and self.evidence_is_distinct(),
            "readback:exporter_served_decision",
            f"the allow decision for {correlation_id} must name the exporter, the tenant and "
            f"this read ({' '.join(expected_authorization(read_step))}), "
            "and be neither an earlier read's decision nor a write's"
            + (f" reasons={'; '.join(ledger_reasons)}" if ledger_reasons else ""),
            readback_dep,
        )

    def commit_governance_export(self) -> None:
        """Save the export: the only place its reply, readback and audit ref enter the receipt.

        Called once the canonical history, the operator history and the export's audit event
        have all confirmed the staged reply, and no id of theirs proves another request.
        """

        if self._pending_export_audit_ref is None:
            return
        self.result.write_readbacks["export_evidence_package"] = self._pending_export_reply
        self.result.captured.update(self._pending_export_captured)
        self.result.audit_refs.append(self._pending_export_audit_ref)
        self._pending_export_audit_ref = None

    def ui_ready(self) -> bool:
        if not self.spec.ui_checks:
            return True
        if self.ui_driver is None:
            ready, detail = False, "no live browser driver configured"
        else:
            ready, detail = self.ui_driver.available()
        return self.result.check(ready, "ui:live_browser", detail, "web")

    # -- negative probes --------------------------------------------------

    def probe_cross_tenant(self) -> bool:
        if self.spec.journey_id == "operations":
            return self._probe_cross_tenant_issue()
        response, _ = self.send(self.spec.cross_tenant, label="cross-tenant")
        refused = not response.failed and response.status in CROSS_TENANT_REFUSALS
        self.result.negative_probes["cross_tenant_denied"] = refused
        return self.result.check(
            refused,
            "negative:cross_tenant_denied",
            _failure_detail(response, expected="403/404/422 for a foreign-tenant record"),
            "tenant-isolation",
        )

    def _probe_cross_tenant_issue(self) -> bool:
        """The home tenant is refused an issue its own tenant is served before and after."""

        response, correlation_id = self.send(self.spec.cross_tenant, label="cross-tenant")
        reread, reread_correlation = self.send(
            grant_step(self.spec, "foreign_reader"), label="foreign-owner-reread"
        )
        proof = {
            "owner_read": dict(self._foreign_issue_view),
            "refusal": {
                "correlation_id": correlation_id,
                "status": response.status,
                "body_read": bool(response.payload),
                "content_paths": store_ops_issue_content_paths(
                    response.payload, self._foreign_issue
                ),
            },
            "owner_reread": foreign_issue_view(reread, reread_correlation),
        }
        self.result.captured["cross_tenant_issue"] = proof
        not_refused = cross_tenant_issue_refusal_problems(proof["refusal"])
        if response.failed:
            not_refused.append(_failure_detail(response))
        not_owned = cross_tenant_issue_owner_problems(
            proof,
            foreign=self.scope.foreign,
            foreign_tenant_id=self.scope.foreign_tenant_id,
        )
        proven = not not_refused and not not_owned
        self.result.negative_probes["cross_tenant_denied"] = proven
        return self.result.check(
            proven,
            "negative:cross_tenant_denied",
            f"status={response.status}, issue served to its own tenant before and after"
            if proven
            else f"refusal={not_refused} ownerReads={not_owned}",
            # Without a leak, an issue that vanished leaves the isolation unproven, not broken.
            "tenant-isolation" if not_refused else "business-data",
        )

    @staticmethod
    def _export_response_leaks_artifact(payload: Mapping[str, Any]) -> bool:
        if any(
            _nonempty_str(payload.get(key))
            for key in ("export_id", "record_hash", "artifact_sha256")
        ):
            return True
        pkg = payload.get("package")
        if isinstance(pkg, Mapping) and any(
            _nonempty_str(pkg.get(key)) for key in ("id", "recordHash", "artifactSha256")
        ):
            return True
        nested = payload.get("export")
        if isinstance(nested, Mapping) and any(
            _nonempty_str(nested.get(key))
            for key in ("export_id", "record_hash", "artifact_sha256")
        ):
            return True
        return False

    @staticmethod
    def _audit_event_row_readable(row: Mapping[str, Any]) -> bool:
        return (
            _nonempty_str(row.get("event_id"))
            and _nonempty_str(row.get("event_type"))
            and _nonempty_str(row.get("actor"))
            and _nonempty_str(row.get("action"))
            and _nonempty_str(row.get("resource"))
            and _nonempty_str(_event_outcome(row))
            and isinstance(row.get("metadata"), Mapping)
        )

    def _verify_export_refusal_audit(
        self,
        correlation_id: str,
        *,
        actor_slot: str,
        allowed_outcomes: Collection[str],
        forbid_allow: bool,
        label: str,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Verify tenant-wide audit trail for a refused export request via exporter's audit:VIEW."""
        reasons: list[str] = []
        ev_resp, events = self.audit_events("exporter", correlation_id)
        if ev_resp.failed or ev_resp.status != 200:
            return None, [f"{label}:audit_events_unreadable(status={ev_resp.status})"]
        raw_events = ev_resp.payload.get("events")
        if not _object_rows(raw_events):
            return None, [f"{label}:audit_events_malformed"]
        if (
            _payload_tenant_mismatch(ev_resp.payload, self.scope.tenant_id)
            or any(row.get("correlation_id") != correlation_id for row in raw_events)
            or any(not self._audit_event_row_readable(row) for row in raw_events)
            or any(
                _canonical_uuid(_as_dict(row.get("metadata")).get("tenant_id"))
                != self.scope.tenant_id
                for row in raw_events
            )
        ):
            return None, [f"{label}:audit_event_unreadable"]
        export_events = [
            ev for ev in events if ev.get("event_type") == "audit.evidence_export.v1"
        ]
        if export_events:
            reasons.append(
                f"{label}:unexpected_export_audit_events(count={len(export_events)})"
            )
        expected_actor = self.scope.account_ids.get(actor_slot)
        expected_authz = ("export", "audit")
        if forbid_allow and any(
            ev.get("event_type") == SECURITY_EVENT_TYPE
            and _event_outcome(ev) == "allow"
            and decision_authorizes(ev.get("action"), ev.get("resource"), expected_authz)
            for ev in events
        ):
            reasons.append(f"{label}:unexpected_export_allow_audit")
        matched: dict[str, Any] | None = None
        for ev in events:
            if ev.get("event_type") != SECURITY_EVENT_TYPE:
                continue
            outcome = _event_outcome(ev)
            meta = _as_dict(ev.get("metadata"))
            tenant_id = _canonical_uuid(meta.get("tenant_id"))
            if (
                outcome in allowed_outcomes
                and _nonempty_str(ev.get("event_id"))
                and ev["event_id"] == ev["event_id"].strip()
                and ev.get("actor") == expected_actor
                and tenant_id == self.scope.tenant_id
                and decision_authorizes(ev.get("action"), ev.get("resource"), expected_authz)
            ):
                matched = {
                    "correlation_id": correlation_id,
                    "authorization_event_id": ev.get("event_id"),
                    "authorization_outcome": outcome,
                    "authorization_action": ev.get("action"),
                    "authorization_resource": ev.get("resource"),
                    "actor": ev.get("actor"),
                    "tenant_id": tenant_id,
                    "export_audit_event_count": len(export_events),
                }
                break
        if matched is None:
            reasons.append(f"{label}:missing_authorization_audit")
            return None, reasons
        return matched, reasons

    def _verify_retained_ledger_state(
        self,
        correlation_id: str,
        *,
        observer_slot: str,
        expected_tenant_id: str,
        expected_match_count: int,
        expected_export_ids: list[str],
        expected_retained_count: Any,
        expected_digest: str | None = None,
        forbid_digest: str | None = None,
        label: str,
    ) -> tuple[dict[str, Any], list[str]]:
        """Verify tenant-scoped retained export ledger state; never treat non-200 as zero."""
        path = f"{V1}/audit/evidence/ledger?{urllib.parse.urlencode({'correlation_id': correlation_id})}"
        resp, _ = self.send(
            Step("read_evidence_ledger", "GET", path, actor=observer_slot),
            actor=observer_slot,
            label=label,
        )
        payload = resp.payload if not resp.failed else {}
        sanitized_proof: dict[str, Any] = {
            "status": resp.status,
            "tenant_id": None,
            "correlation_id": None,
            "correlation_match_count": None,
            "correlation_export_ids": None,
            "tenant_retained_count": None,
            "tenant_retained_digest": None,
            "observer_coverage": None,
        }
        reasons: list[str] = []
        if resp.failed or resp.status != 200:
            return sanitized_proof, [f"{label}:ledger_unreadable(status={resp.status})"]
        if find_surrogate_values(payload):
            reasons.append(f"{label}:ledger_surrogate_values_present")
        if _forbidden_keys(payload):
            reasons.append(f"{label}:ledger_forbidden_keys_present")
        parsed_tenant_id = _canonical_uuid(payload.get("tenant_id"))
        parsed_corr_id = payload.get("correlation_id")
        parsed_match_count = payload.get("correlation_match_count")
        parsed_export_ids = payload.get("correlation_export_ids")
        parsed_retained_count = payload.get("tenant_retained_count")
        parsed_digest = payload.get("tenant_retained_digest")
        parsed_coverage = payload.get("observer_coverage")
        reasons.extend(_ledger_observer_coverage_problems(parsed_coverage, label=label))
        if parsed_tenant_id != expected_tenant_id:
            reasons.append(f"{label}:ledger_tenant_mismatch")
        if parsed_corr_id != correlation_id:
            reasons.append(f"{label}:ledger_correlation_mismatch")
        if type(parsed_match_count) is not int or parsed_match_count != expected_match_count:
            reasons.append(f"{label}:ledger_correlation_match_count_mismatch")
        if (
            not isinstance(parsed_export_ids, list)
            or not all(_nonempty_str(eid) for eid in parsed_export_ids)
            or parsed_export_ids != expected_export_ids
        ):
            reasons.append(f"{label}:ledger_correlation_export_ids_mismatch")
        if (
            type(expected_retained_count) is not int
            or type(parsed_retained_count) is not int
            or parsed_retained_count != expected_retained_count
        ):
            reasons.append(f"{label}:ledger_retained_count_mismatch")
        if not isinstance(parsed_digest, str) or not HEX64_PATTERN.fullmatch(parsed_digest):
            reasons.append(f"{label}:ledger_digest_invalid")
        else:
            if expected_digest is not None and parsed_digest != expected_digest:
                reasons.append(f"{label}:ledger_digest_changed")
            if forbid_digest is not None and parsed_digest == forbid_digest:
                reasons.append(f"{label}:ledger_digest_unchanged")
        if reasons:
            return sanitized_proof, reasons
        proof: dict[str, Any] = {
            "status": resp.status,
            "tenant_id": parsed_tenant_id,
            "correlation_id": parsed_corr_id,
            "correlation_match_count": parsed_match_count,
            "correlation_export_ids": list(parsed_export_ids),
            "tenant_retained_count": parsed_retained_count,
            "tenant_retained_digest": parsed_digest,
            "observer_coverage": copy.deepcopy(parsed_coverage),
        }
        return proof, []

    def _verify_foreign_tenant_no_export_audit(
        self,
        correlation_id: str,
        *,
        label: str,
    ) -> tuple[dict[str, Any], list[str]]:
        """Verify foreign-tenant audit trail has zero export or allow events for ``correlation_id``."""
        ev_resp, events = self.audit_events("foreign_exporter", correlation_id)
        proof: dict[str, Any] = {
            "status": ev_resp.status,
            "tenant_id": self.scope.foreign_tenant_id,
            "correlation_id": correlation_id,
            "export_audit_event_count": None,
            "foreign_allow_event_count": None,
        }
        if ev_resp.failed or ev_resp.status != 200:
            return proof, [f"{label}:foreign_audit_events_unreadable(status={ev_resp.status})"]
        raw_events = ev_resp.payload.get("events")
        if not _object_rows(raw_events):
            return proof, [f"{label}:foreign_audit_events_malformed"]
        reasons: list[str] = []
        if _payload_tenant_mismatch(ev_resp.payload, self.scope.foreign_tenant_id):
            reasons.append(f"{label}:foreign_audit_tenant_mismatch")
        if any(row.get("correlation_id") != correlation_id for row in raw_events):
            reasons.append(f"{label}:foreign_audit_correlation_mismatch")
        if any(not self._audit_event_row_readable(row) for row in raw_events):
            reasons.append(f"{label}:foreign_audit_event_unreadable")
        if any(
            _canonical_uuid(_as_dict(ev.get("metadata")).get("tenant_id"))
            != self.scope.foreign_tenant_id
            for ev in raw_events
        ):
            reasons.append(f"{label}:foreign_audit_tenant_mismatch")
        if reasons:
            return proof, reasons
        export_events = [
            ev for ev in events if ev.get("event_type") == "audit.evidence_export.v1"
        ]
        allow_events = [
            ev
            for ev in events
            if ev.get("event_type") == SECURITY_EVENT_TYPE
            and _event_outcome(ev) == "allow"
            and decision_authorizes(ev.get("action"), ev.get("resource"), ("export", "audit"))
        ]
        proof["export_audit_event_count"] = len(export_events)
        proof["foreign_allow_event_count"] = len(allow_events)
        if export_events:
            reasons.append(
                f"{label}:unexpected_foreign_export_audit_events(count={len(export_events)})"
            )
        if allow_events:
            reasons.append(
                f"{label}:unexpected_foreign_export_allow_events(count={len(allow_events)})"
            )
        return proof, reasons

    def _verify_canonical_sources_unchanged(
        self,
        label: str,
        *,
        observer_slot: str = "exporter",
        step_name: str = "read_evidence_sources",
        expected_tenant_id: str | None = None,
        expected_decision_id: str | None = None,
        forbidden_decision_id: str | None = None,
        expected_capture_key: str = "exporter_read",
    ) -> tuple[bool, str | None, list[str]]:
        """Confirm durable canonical sources stay tenant-scoped and unchanged after refusal."""
        sources_step = next(
            (step for step in self.spec.extra_reads if step.name == step_name),
            None,
        )
        if sources_step is None:
            return False, None, [f"{label}:missing_sources_step"]
        resp, _ = self.send(sources_step, actor=observer_slot, label=label)
        if resp.failed or resp.status != 200:
            return False, None, [f"{label}:sources_unreadable(status={resp.status})"]
        payload = resp.payload
        target_tenant = expected_tenant_id or self.scope.tenant_id
        if _payload_tenant_mismatch(payload, target_tenant):
            return False, None, [f"{label}:sources_foreign_tenant"]
        sources = payload.get("sources")
        if not _object_rows(sources):
            return False, None, [f"{label}:sources_not_object_rows"]
        hidden_decision_id = (
            forbidden_decision_id
            if forbidden_decision_id is not None
            else self.scope.foreign.get("evidence_decision_id")
        )
        if hidden_decision_id and any(
            row.get("decision_id") == hidden_decision_id for row in sources
        ):
            return False, None, [f"{label}:foreign_decision_visible_in_sources"]
        expected_read = _as_dict(self.result.captured.get(expected_capture_key))
        decision_id = (
            expected_decision_id
            if expected_decision_id is not None
            else self.scope.records.get("evidence_decision_id")
        )
        matched = [row for row in sources if row.get("decision_id") == decision_id]
        if len(matched) != 1:
            return False, None, [f"{label}:decision_source_count={len(matched)}"]
        src = matched[0]
        if (
            src.get("decision_version") != expected_read.get("decision_version")
            or src.get("source_digest") != expected_read.get("source_digest")
            or not isinstance(src.get("source_digest"), str)
            or not HEX64_PATTERN.fullmatch(src["source_digest"])
        ):
            return False, None, [f"{label}:decision_source_changed"]
        return True, src["source_digest"], []

    def probe_decision_role_export_denied(self, before: Mapping[str, Any]) -> bool:
        """Decision role cannot export via formal operator or direct audit route and leaves no side effects."""
        export_step = next(
            (step for step in self.spec.writes if step.name == "export_evidence_package"),
            None,
        )
        if export_step is None:
            return True
        decision_id = self.scope.records.get("evidence_decision_id", "")
        raw_operator_body = _as_dict(
            _as_dict(self.scope.writes.get("export_evidence_package")).get("body")
        )
        audit_body = _audit_export_body_from_operator(
            raw_operator_body, decision_id=decision_id
        )
        legacy_probe = Step(
            name=export_step.name,
            method=export_step.method,
            path=export_step.path,
            actor="primary",
            body_from=export_step.body_from,
            body_overrides={"decisionId": "{record.evidence_decision_id}"},
            idempotent=True,
        )
        legacy_resp, legacy_corr = self.send(
            legacy_probe, actor="primary", label="decision-export-denied-operator"
        )
        canonical_corr = self._correlation("decision-export-denied-canonical")
        self.result.correlation_ids["decision_role_export_denied_canonical"] = canonical_corr
        self.result.correlation_ids["decision_role_export_denied_legacy"] = legacy_corr
        canonical_headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "x-correlation-id": canonical_corr,
            "idempotency-key": f"idem-{canonical_corr}",
            "origin": self.origin,
            "cookie": _cookie_header(self.cookies.get("primary", {})),
        }
        op_role = self.spec.operator_role_for("primary")
        if op_role:
            canonical_headers["x-operator-role"] = op_role
        canonical_resp = self.http.request(
            "POST",
            f"{V1}/audit/evidence/export",
            headers=canonical_headers,
            body=audit_body,
        )
        reasons: list[str] = []
        canonical_refused = not canonical_resp.failed and canonical_resp.status in DENIED_STATUSES
        legacy_refused = not legacy_resp.failed and legacy_resp.status in DENIED_STATUSES
        if not canonical_refused:
            reasons.append(f"canonical_status={canonical_resp.status}")
        if not legacy_refused:
            reasons.append(f"operator_status={legacy_resp.status}")
        canonical_leaked = not canonical_resp.failed and self._export_response_leaks_artifact(
            canonical_resp.payload
        )
        legacy_leaked = not legacy_resp.failed and self._export_response_leaks_artifact(
            legacy_resp.payload
        )
        if canonical_leaked:
            reasons.append("canonical_response_leaked_export_artifact")
        if legacy_leaked:
            reasons.append("operator_response_leaked_export_artifact")
        canonical_audit, canonical_audit_reasons = self._verify_export_refusal_audit(
            canonical_corr,
            actor_slot="primary",
            allowed_outcomes={"deny"},
            forbid_allow=True,
            label="canonical",
        )
        legacy_audit, legacy_audit_reasons = self._verify_export_refusal_audit(
            legacy_corr,
            actor_slot="primary",
            allowed_outcomes={"deny"},
            forbid_allow=True,
            label="operator",
        )
        reasons.extend(canonical_audit_reasons)
        reasons.extend(legacy_audit_reasons)
        before_home = _as_dict(self.result.captured.get("exporter_read"))
        before_exports = before_home.get("exports")
        before_op_packages = before_home.get("operator_packages")
        canonical_ledger, canonical_ledger_reasons = self._verify_retained_ledger_state(
            canonical_corr,
            observer_slot="exporter",
            expected_tenant_id=self.scope.tenant_id,
            expected_match_count=0,
            expected_export_ids=[],
            expected_retained_count=before_home.get("tenant_retained_count"),
            expected_digest=before_home.get("tenant_retained_digest"),
            label="canonical-ledger",
        )
        legacy_ledger, legacy_ledger_reasons = self._verify_retained_ledger_state(
            legacy_corr,
            observer_slot="exporter",
            expected_tenant_id=self.scope.tenant_id,
            expected_match_count=0,
            expected_export_ids=[],
            expected_retained_count=before_home.get("tenant_retained_count"),
            expected_digest=before_home.get("tenant_retained_digest"),
            label="operator-ledger",
        )
        reasons.extend(canonical_ledger_reasons)
        reasons.extend(legacy_ledger_reasons)
        canonical_foreign_audit, canonical_foreign_audit_reasons = (
            self._verify_foreign_tenant_no_export_audit(
                canonical_corr,
                label="canonical-foreign-audit",
            )
        )
        legacy_foreign_audit, legacy_foreign_audit_reasons = (
            self._verify_foreign_tenant_no_export_audit(
                legacy_corr,
                label="operator-foreign-audit",
            )
        )
        reasons.extend(canonical_foreign_audit_reasons)
        reasons.extend(legacy_foreign_audit_reasons)
        snap, _ = self.send(self.spec.readback, actor="primary", label="decision-export-denied-snapshot")
        exports_resp, _ = self.send(
            grant_step(self.spec, "exporter"),
            actor="exporter",
            label="decision-export-denied-exports",
        )
        op_packages_resp, op_packages_corr = self.send(
            Step(
                "read_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="exporter",
            ),
            actor="exporter",
            label="decision-export-denied-operator-packages",
        )
        sources_ok, source_digest, source_reasons = self._verify_canonical_sources_unchanged(
            "decision-export-denied-sources"
        )
        reasons.extend(source_reasons)
        exports_rows = (
            exports_resp.payload.get("exports")
            if not exports_resp.failed and exports_resp.status == 200
            else None
        )
        op_packages_rows = (
            op_packages_resp.payload.get("items")
            if not op_packages_resp.failed and op_packages_resp.status == 200
            else None
        )
        snap_packages_ok = (
            snap.payload.get("evidencePackages") == self.before_payload.get("evidencePackages")
            if self.before_payload.get("evidencePackages") is None
            else _export_history_rows_unchanged_or_delivered(
                self.before_payload.get("evidencePackages"),
                snap.payload.get("evidencePackages"),
                operator_format=True,
            )
        )
        snap_unchanged = (
            not snap.failed
            and snap.status == 200
            and self._is_bound_record(snap.payload)
            and _same_json(self.identity(snap.payload), before)
            and snap_packages_ok
            and snap.payload.get("auditRows") == self.before_payload.get("auditRows")
        )
        if not snap_unchanged:
            reasons.append("governance_snapshot_changed")
        prev_home_exports = getattr(self, "_latest_home_exports", before_exports)
        prev_home_op_packages = getattr(self, "_latest_home_op_packages", before_op_packages)
        before_foreign_home = _as_dict(self.result.captured.get("foreign_exporter_read"))
        prev_foreign_exports = getattr(
            self, "_latest_foreign_exports", before_foreign_home.get("exports")
        )
        prev_foreign_op_packages = getattr(
            self, "_latest_foreign_op_packages", before_foreign_home.get("operator_packages")
        )
        foreign_decision_id = self.scope.foreign.get("evidence_decision_id")
        decision_exports_eval = evaluate_governance_export_history(
            exports_rows,
            operator_format=False,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
            ],
            payload=exports_resp.payload if not exports_resp.failed else {},
            status=exports_resp.status,
            failed=exports_resp.failed,
            baseline_rows=before_exports,
            prev_same_format_rows=prev_home_exports,
            prev_sequence_rows=prev_home_op_packages,
            prev_sequence_operator=True,
            default_dependency="authorization",
            label="decision_refusal_home_canonical",
        )
        exporter_exports_unchanged = decision_exports_eval.ok
        if not exporter_exports_unchanged:
            reasons.append(f"exporter_exports_changed(status={exports_resp.status})")
            reasons.extend(decision_exports_eval.reasons)
        else:
            self._latest_home_exports = copy.deepcopy(exports_rows)
        decision_op_eval = evaluate_governance_export_history(
            op_packages_rows,
            operator_format=True,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=self.scope.account_ids.get("exporter"),
            opposite_tenant_histories=[
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
            ],
            payload=op_packages_resp.payload if not op_packages_resp.failed else {},
            status=op_packages_resp.status,
            failed=op_packages_resp.failed,
            expected_correlation_id=op_packages_corr,
            baseline_rows=before_op_packages,
            prev_same_format_rows=prev_home_op_packages,
            prev_sequence_rows=exports_rows if _object_rows(exports_rows) else None,
            prev_sequence_operator=False,
            default_dependency="authorization",
            label="decision_refusal_home_operator",
        )
        exporter_op_packages_unchanged = decision_op_eval.ok
        if not exporter_op_packages_unchanged:
            reasons.append(f"exporter_operator_packages_changed(status={op_packages_resp.status})")
            reasons.extend(decision_op_eval.reasons)
        else:
            self._latest_home_op_packages = copy.deepcopy(op_packages_rows)
        self.result.captured["decision_role_export_denied"] = {
            "canonical": (
                {
                    **canonical_audit,
                    "status": canonical_resp.status,
                    "ledger": canonical_ledger,
                    "foreign_audit": canonical_foreign_audit,
                }
                if canonical_audit is not None
                else {
                    "correlation_id": canonical_corr,
                    "status": canonical_resp.status,
                    "ledger": canonical_ledger,
                    "foreign_audit": canonical_foreign_audit,
                }
            ),
            "legacy": (
                {
                    **legacy_audit,
                    "status": legacy_resp.status,
                    "ledger": legacy_ledger,
                    "foreign_audit": legacy_foreign_audit,
                }
                if legacy_audit is not None
                else {
                    "correlation_id": legacy_corr,
                    "status": legacy_resp.status,
                    "ledger": legacy_ledger,
                    "foreign_audit": legacy_foreign_audit,
                }
            ),
            "exporter_exports_status": exports_resp.status,
            "exporter_exports_count": (
                len(exports_rows) if exporter_exports_unchanged else None
            ),
            "exporter_exports": (
                copy.deepcopy(exports_rows) if exporter_exports_unchanged else None
            ),
            "exporter_operator_packages_status": op_packages_resp.status,
            "exporter_operator_packages_correlation_id": (
                decision_op_eval.verified_correlation_id
            ),
            "exporter_operator_packages_count": decision_op_eval.verified_count,
            "exporter_operator_packages": (
                copy.deepcopy(op_packages_rows) if exporter_op_packages_unchanged else None
            ),
            "source_digest": source_digest,
        }
        distinct_ok = self.evidence_is_distinct()
        if not distinct_ok:
            reasons.append("refusal_audit_identities_not_distinct")
        ok = (
            canonical_refused
            and legacy_refused
            and not canonical_leaked
            and not legacy_leaked
            and canonical_audit is not None
            and legacy_audit is not None
            and not canonical_audit_reasons
            and not legacy_audit_reasons
            and not canonical_ledger_reasons
            and not legacy_ledger_reasons
            and not canonical_foreign_audit_reasons
            and not legacy_foreign_audit_reasons
            and snap_unchanged
            and exporter_exports_unchanged
            and exporter_op_packages_unchanged
            and sources_ok
            and distinct_ok
        )
        self.result.negative_probes["decision_role_export_denied"] = ok
        return self.result.check(
            ok,
            "negative:decision_role_export_denied",
            (
                f"canonical={canonical_resp.status} operator={legacy_resp.status} "
                f"(expected 401/403) stateAndExportsUnchanged={snap_unchanged and exporter_exports_unchanged and exporter_op_packages_unchanged}"
                + (f" reasons={'; '.join(reasons)}" if reasons else "")
            ),
            "authorization",
        )

    def probe_cross_tenant_export_denied(self) -> bool:
        """Exporter cannot export a foreign-tenant SiteScore decision and leaves no side effects."""
        export_step = next(
            (step for step in self.spec.writes if step.name == "export_evidence_package"),
            None,
        )
        if export_step is None:
            return True
        home_decision_id = self.scope.records.get("evidence_decision_id")
        foreign_decision_id = self.scope.foreign.get("evidence_decision_id")
        before_home = _as_dict(self.result.captured.get("exporter_read"))
        before_foreign = _as_dict(self.result.captured.get("foreign_exporter_read"))
        foreign_version = before_foreign.get("decision_version")
        foreign_period_start = before_foreign.get("period_start")
        foreign_period_end = before_foreign.get("period_end")
        probe_body = copy.deepcopy(
            _as_dict(_as_dict(self.scope.writes.get(export_step.body_from)).get("body"))
        )
        probe_body["decisionId"] = foreign_decision_id
        probe_body["expectedDecisionVersion"] = foreign_version
        probe_body["dateFrom"] = foreign_period_start
        probe_body["dateTo"] = foreign_period_end
        probe_body.pop("expectedDocumentSha256", None)
        probe_body_problems = _governance_export_body_problems(
            probe_body, expected_decision_id=foreign_decision_id
        )
        fp_start = _parse_iso_datetime(foreign_period_start)
        fp_end = _parse_iso_datetime(foreign_period_end)
        probe_from = _parse_governance_window_bound(
            probe_body.get("dateFrom"), end_of_day=False
        )
        probe_to = _parse_governance_window_bound(
            probe_body.get("dateTo"), end_of_day=True
        )
        window_ok = (
            fp_start is not None
            and fp_end is not None
            and probe_from is not None
            and probe_to is not None
            and probe_from <= fp_start <= fp_end <= probe_to
        )
        if probe_body_problems or not window_ok or "expectedDocumentSha256" in probe_body:
            preflight_reasons = list(probe_body_problems)
            if not window_ok:
                preflight_reasons.append("foreign source period must lie within probe window")
            if "expectedDocumentSha256" in probe_body:
                preflight_reasons.append("probe body must not include expectedDocumentSha256")
            self.result.negative_probes["cross_tenant_export_denied"] = False
            return self.result.check(
                False,
                "negative:cross_tenant_export_denied",
                "invalid foreign export probe selection: " + "; ".join(preflight_reasons),
                "tenant-isolation",
            )
        response, cross_corr = self.send(
            export_step,
            actor="exporter",
            label="cross-tenant-export",
            body_override=probe_body,
        )
        self.result.correlation_ids["cross_tenant_export_denied"] = cross_corr
        reasons: list[str] = []
        refused = not response.failed and response.status in CROSS_TENANT_EXPORT_REFUSALS
        if not refused:
            reasons.append(f"status={response.status}")
        leaked = not response.failed and self._export_response_leaks_artifact(response.payload)
        if leaked:
            reasons.append("response_leaked_export_artifact")
        cross_audit, cross_audit_reasons = self._verify_export_refusal_audit(
            cross_corr,
            actor_slot="exporter",
            allowed_outcomes={"allow", "deny"},
            forbid_allow=False,
            label="cross-tenant",
        )
        reasons.extend(cross_audit_reasons)
        home_ledger, home_ledger_reasons = self._verify_retained_ledger_state(
            cross_corr,
            observer_slot="exporter",
            expected_tenant_id=self.scope.tenant_id,
            expected_match_count=0,
            expected_export_ids=[],
            expected_retained_count=before_home.get("tenant_retained_count"),
            expected_digest=before_home.get("tenant_retained_digest"),
            label="cross-tenant-home-ledger",
        )
        foreign_audit, foreign_audit_reasons = self._verify_foreign_tenant_no_export_audit(
            cross_corr,
            label="cross-tenant-foreign-audit",
        )
        foreign_ledger, foreign_ledger_reasons = self._verify_retained_ledger_state(
            cross_corr,
            observer_slot="foreign_exporter",
            expected_tenant_id=self.scope.foreign_tenant_id,
            expected_match_count=0,
            expected_export_ids=[],
            expected_retained_count=before_foreign.get("tenant_retained_count"),
            expected_digest=before_foreign.get("tenant_retained_digest"),
            label="cross-tenant-foreign-ledger",
        )
        reasons.extend(home_ledger_reasons)
        reasons.extend(foreign_audit_reasons)
        reasons.extend(foreign_ledger_reasons)
        exports_resp, _ = self.send(
            grant_step(self.spec, "exporter"),
            actor="exporter",
            label="cross-tenant-export-readback",
        )
        foreign_exports_resp, _ = self.send(
            grant_step(self.spec, "foreign_exporter"),
            actor="foreign_exporter",
            label="cross-tenant-foreign-export-readback",
        )
        op_packages_resp, op_packages_corr = self.send(
            Step(
                "read_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="exporter",
            ),
            actor="exporter",
            label="cross-tenant-operator-packages-readback",
        )
        foreign_op_packages_resp, foreign_op_packages_corr = self.send(
            Step(
                "read_foreign_operator_evidence_packages",
                "GET",
                f"{V1}/operator/governance/evidence-packages",
                actor="foreign_exporter",
            ),
            actor="foreign_exporter",
            label="cross-tenant-foreign-operator-packages-readback",
        )
        sources_ok, source_digest, source_reasons = self._verify_canonical_sources_unchanged(
            "cross-tenant-export-sources"
        )
        foreign_sources_ok, foreign_source_digest, foreign_source_reasons = (
            self._verify_canonical_sources_unchanged(
                "cross-tenant-foreign-export-sources",
                observer_slot="foreign_exporter",
                step_name="read_foreign_evidence_sources",
                expected_tenant_id=self.scope.foreign_tenant_id,
                expected_decision_id=foreign_decision_id,
                forbidden_decision_id=home_decision_id,
                expected_capture_key="foreign_exporter_read",
            )
        )
        reasons.extend(source_reasons)
        reasons.extend(foreign_source_reasons)
        before_exports = before_home.get("exports")
        before_foreign_exports = before_foreign.get("exports")
        before_op_packages = before_home.get("operator_packages")
        before_foreign_op_packages = before_foreign.get("operator_packages")
        exports_rows = (
            exports_resp.payload.get("exports")
            if not exports_resp.failed and exports_resp.status == 200
            else None
        )
        foreign_exports_rows = (
            foreign_exports_resp.payload.get("exports")
            if not foreign_exports_resp.failed and foreign_exports_resp.status == 200
            else None
        )
        op_packages_rows = (
            op_packages_resp.payload.get("items")
            if not op_packages_resp.failed and op_packages_resp.status == 200
            else None
        )
        foreign_op_packages_rows = (
            foreign_op_packages_resp.payload.get("items")
            if not foreign_op_packages_resp.failed and foreign_op_packages_resp.status == 200
            else None
        )
        prev_home_exports = getattr(self, "_latest_home_exports", before_exports)
        prev_home_op_packages = getattr(self, "_latest_home_op_packages", before_op_packages)
        prev_foreign_exports = getattr(
            self, "_latest_foreign_exports", before_foreign_exports
        )
        prev_foreign_op_packages = getattr(
            self, "_latest_foreign_op_packages", before_foreign_op_packages
        )
        cross_home_exports_eval = evaluate_governance_export_history(
            exports_rows,
            operator_format=False,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
                (foreign_exports_rows, False),
                (foreign_op_packages_rows, True),
            ],
            payload=exports_resp.payload if not exports_resp.failed else {},
            status=exports_resp.status,
            failed=exports_resp.failed,
            baseline_rows=before_exports,
            prev_same_format_rows=prev_home_exports,
            prev_sequence_rows=prev_home_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="cross_refusal_home_canonical",
        )
        cross_home_op_eval = evaluate_governance_export_history(
            op_packages_rows,
            operator_format=True,
            tenant_id=self.scope.tenant_id,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=self.scope.account_ids.get("exporter"),
            opposite_tenant_histories=[
                (prev_foreign_exports, False),
                (prev_foreign_op_packages, True),
                (foreign_exports_rows, False),
                (foreign_op_packages_rows, True),
            ],
            payload=op_packages_resp.payload if not op_packages_resp.failed else {},
            status=op_packages_resp.status,
            failed=op_packages_resp.failed,
            expected_correlation_id=op_packages_corr,
            baseline_rows=before_op_packages,
            prev_same_format_rows=prev_home_op_packages,
            prev_sequence_rows=exports_rows if _object_rows(exports_rows) else None,
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="cross_refusal_home_operator",
        )
        cross_foreign_exports_eval = evaluate_governance_export_history(
            foreign_exports_rows,
            operator_format=False,
            tenant_id=self.scope.foreign_tenant_id,
            forbidden_decision_id=home_decision_id,
            opposite_tenant_histories=[
                (prev_home_exports, False),
                (prev_home_op_packages, True),
                (exports_rows, False),
                (op_packages_rows, True),
            ],
            payload=(
                foreign_exports_resp.payload if not foreign_exports_resp.failed else {}
            ),
            status=foreign_exports_resp.status,
            failed=foreign_exports_resp.failed,
            baseline_rows=before_foreign_exports,
            prev_same_format_rows=prev_foreign_exports,
            prev_sequence_rows=prev_foreign_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="cross_refusal_foreign_canonical",
        )
        cross_foreign_op_eval = evaluate_governance_export_history(
            foreign_op_packages_rows,
            operator_format=True,
            tenant_id=self.scope.foreign_tenant_id,
            forbidden_decision_id=home_decision_id,
            expected_actor=self.scope.account_ids.get("foreign_exporter"),
            opposite_tenant_histories=[
                (prev_home_exports, False),
                (prev_home_op_packages, True),
                (exports_rows, False),
                (op_packages_rows, True),
            ],
            payload=(
                foreign_op_packages_resp.payload
                if not foreign_op_packages_resp.failed
                else {}
            ),
            status=foreign_op_packages_resp.status,
            failed=foreign_op_packages_resp.failed,
            expected_correlation_id=foreign_op_packages_corr,
            baseline_rows=before_foreign_op_packages,
            prev_same_format_rows=prev_foreign_op_packages,
            prev_sequence_rows=(
                foreign_exports_rows if _object_rows(foreign_exports_rows) else None
            ),
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="cross_refusal_foreign_operator",
        )
        if cross_home_exports_eval.foreign_decision:
            reasons.append("foreign_decision_export_present_in_history")
        if cross_home_op_eval.foreign_decision:
            reasons.append("foreign_decision_export_present_in_operator_history")
        if cross_foreign_exports_eval.foreign_decision:
            reasons.append("home_decision_export_present_in_foreign_history")
        if cross_foreign_op_eval.foreign_decision:
            reasons.append("home_decision_export_present_in_foreign_operator_history")
        if any(
            ev.shared_export_id
            for ev in (
                cross_home_exports_eval,
                cross_home_op_eval,
                cross_foreign_exports_eval,
                cross_foreign_op_eval,
            )
        ):
            reasons.append("home_and_foreign_histories_share_export_id")
        unchanged = cross_home_exports_eval.ok
        if not unchanged:
            reasons.append(f"exporter_exports_changed(status={exports_resp.status})")
            reasons.extend(cross_home_exports_eval.reasons)
        else:
            self._latest_home_exports = copy.deepcopy(exports_rows)
        foreign_unchanged = cross_foreign_exports_eval.ok
        if not foreign_unchanged:
            reasons.append(f"foreign_exports_changed(status={foreign_exports_resp.status})")
            reasons.extend(cross_foreign_exports_eval.reasons)
        else:
            self._latest_foreign_exports = copy.deepcopy(foreign_exports_rows)
        op_unchanged = cross_home_op_eval.ok
        if not op_unchanged:
            reasons.append(f"exporter_operator_packages_changed(status={op_packages_resp.status})")
            reasons.extend(cross_home_op_eval.reasons)
        else:
            self._latest_home_op_packages = copy.deepcopy(op_packages_rows)
        foreign_op_unchanged = cross_foreign_op_eval.ok
        if not foreign_op_unchanged:
            reasons.append(
                f"foreign_operator_packages_changed(status={foreign_op_packages_resp.status})"
            )
            reasons.extend(cross_foreign_op_eval.reasons)
        else:
            self._latest_foreign_op_packages = copy.deepcopy(foreign_op_packages_rows)
        base_proof = (
            {**cross_audit}
            if cross_audit is not None
            else {"correlation_id": cross_corr}
        )
        self.result.captured["cross_tenant_export_denied"] = {
            **base_proof,
            "decision_id": foreign_decision_id,
            "expected_decision_version": foreign_version,
            "date_from": probe_body["dateFrom"],
            "date_to": probe_body["dateTo"],
            "has_expected_document_sha256": "expectedDocumentSha256" in probe_body,
            "status": response.status,
            "exporter_exports_status": exports_resp.status,
            "exporter_exports_count": len(exports_rows) if unchanged else None,
            "exporter_exports": (
                copy.deepcopy(exports_rows) if unchanged else None
            ),
            "exporter_operator_packages_status": op_packages_resp.status,
            "exporter_operator_packages_correlation_id": (
                cross_home_op_eval.verified_correlation_id
            ),
            "exporter_operator_packages_count": cross_home_op_eval.verified_count,
            "exporter_operator_packages": (
                copy.deepcopy(op_packages_rows) if op_unchanged else None
            ),
            "source_digest": source_digest,
            "home_ledger": home_ledger,
            "foreign_audit": foreign_audit,
            "foreign_ledger": foreign_ledger,
            "foreign_exports_status": foreign_exports_resp.status,
            "foreign_exports_count": (
                len(foreign_exports_rows) if foreign_unchanged else None
            ),
            "foreign_exports": (
                copy.deepcopy(foreign_exports_rows)
                if foreign_unchanged
                else None
            ),
            "foreign_operator_packages_status": foreign_op_packages_resp.status,
            "foreign_operator_packages_correlation_id": (
                cross_foreign_op_eval.verified_correlation_id
            ),
            "foreign_operator_packages_count": cross_foreign_op_eval.verified_count,
            "foreign_operator_packages": (
                copy.deepcopy(foreign_op_packages_rows)
                if foreign_op_unchanged
                else None
            ),
            "foreign_source_digest": foreign_source_digest,
        }
        distinct_ok = self.evidence_is_distinct()
        if not distinct_ok:
            reasons.append("refusal_audit_identities_not_distinct")
        ok = (
            refused
            and not leaked
            and cross_audit is not None
            and not cross_audit_reasons
            and not home_ledger_reasons
            and not foreign_audit_reasons
            and not foreign_ledger_reasons
            and unchanged
            and foreign_unchanged
            and op_unchanged
            and foreign_op_unchanged
            and sources_ok
            and foreign_sources_ok
            and distinct_ok
        )
        self.result.negative_probes["cross_tenant_export_denied"] = ok
        return self.result.check(
            ok,
            "negative:cross_tenant_export_denied",
            f"status={response.status} (expected 403/404) exportsUnchanged={unchanged and foreign_unchanged and op_unchanged and foreign_op_unchanged}"
            + (f" reasons={'; '.join(reasons)}" if reasons else ""),
            "tenant-isolation",
        )

    def probe_denied_role(self, before: Mapping[str, Any]) -> bool:
        response, _ = self.send(self.spec.writes[0], actor="denied", label="denied-role")
        refused = not response.failed and response.status in DENIED_STATUSES
        readback, _ = self.send(self.spec.readback, label="denied-role-readback")
        unchanged = (
            not readback.failed
            and readback.status == 200
            and self._is_bound_record(readback.payload)
            and _same_json(self.identity(readback.payload), before)
        )
        self.result.negative_probes["wrong_role_denied"] = refused and unchanged
        return self.result.check(
            refused and unchanged,
            "negative:wrong_role_denied",
            f"status={response.status} (expected 401/403) recordUnchanged={unchanged}",
            "authorization",
        )

    # -- business path ----------------------------------------------------

    def perform_writes(self) -> bool:
        for step in self.spec.writes:
            response, correlation_id = self.send(step)
            self.result.correlation_ids[step.name] = correlation_id
            payload = response.payload if not response.failed else {}
            price_act = (
                _as_dict(self.scope.writes.get("price_action")).get("action")
                if self.spec.journey_id == "growth" and step.name == "price_action"
                else None
            )
            if price_act == "activate" and "plan_id" not in payload:
                # ActivationResult names its plan inside each part, not at the root.
                payload = {**payload, "plan_id": dig(payload, "execution.plan_id")}
            is_gov_export = (
                self.spec.journey_id == "governance" and step.name == "export_evidence_package"
            )
            missing = self._missing(payload, step.required)
            empty = self._empty_lists(payload, step.nonempty_lists)
            mismatched = self._mismatches(payload, step.response_bindings)
            if not is_gov_export:
                self.result.write_readbacks[step.name] = self._served_bindings(
                    payload, step.response_bindings
                )
            replayed = replayed_write_markers(
                payload,
                headers=getattr(response, "headers", None),
                include_values=not is_gov_export,
            )
            problems = (
                (f" replayed={replayed}" if replayed else "")
                + (f" missing={missing}" if missing else "")
                + (f" emptyLists={empty}" if empty else "")
                + (f" mismatched={mismatched}" if mismatched else "")
            )
            if not self.result.check(
                not response.failed
                and response.status in step.expect
                and not replayed
                and not missing
                and not empty
                and not mismatched,
                f"write:{step.name}",
                _failure_detail(response, expected=str(sorted(step.expect))) + problems,
                "business-write",
            ):
                return False
            if is_gov_export:
                expected_export = governance_export_outcome(
                    _as_dict(
                        _as_dict(self.scope.writes.get("export_evidence_package")).get("body")
                    ),
                    decision_id=self.scope.records.get("evidence_decision_id"),
                )
                meta_eval = validate_governance_export_response_metadata(
                    payload,
                    tenant_id=self.scope.tenant_id,
                    expected_actor=self.scope.account_ids.get("exporter"),
                    expected_actor_roles=_as_dict(
                        self.result.actor.get("verified_business_roles")
                    ).get("exporter"),
                    expected_correlation_id=correlation_id,
                    expected_source_digest=_as_dict(
                        self.result.captured.get("exporter_read")
                    ).get("source_digest"),
                    expected_export=expected_export,
                )
                if not self.result.check(
                    meta_eval.ok,
                    "write:export_evidence_package:metadata",
                    "valid" if meta_eval.ok else "; ".join(meta_eval.reasons),
                    meta_eval.dependency,
                ):
                    return False
                self._pending_export_reply = meta_eval.evidence
                self._pending_export_captured = dict(meta_eval.captured)
            else:
                for name, dotted in step.capture.items():
                    value = dig(payload, self.path_of(dotted))
                    if not self.result.check(
                        _nonempty_str(value),
                        f"write:{step.name}:capture:{name}",
                        f"{dotted}={'present' if _nonempty_str(value) else '<missing or not one string>'}",
                        "business-write",
                    ):
                        return False
                    self.captured[name] = value
                    self.result.captured[name] = value
                self.write_responses[step.name] = copy.deepcopy(payload)
            if self.spec.journey_id == "operations" and step.name == "transition":
                op_write = _as_dict(self.scope.writes.get("transition"))
                op_action = str(op_write.get("action") or "")
                op_body = _as_dict(op_write.get("body"))
                history_key = "outcomeReviews" if op_action == "outcome" else "workflowRecords"
                other_key = "workflowRecords" if op_action == "outcome" else "outcomeReviews"
                before_issue = _as_dict(self.before_payload.get("issue"))
                written_issue = _as_dict(payload.get("issue"))
                audit_ev = _as_dict(payload.get("auditEvent"))
                audit_meta = _as_dict(audit_ev.get("metadata"))
                rec_ok, rec, rec_hash = _operations_workflow_record_valid(
                    action=op_action,
                    before_rows=before_issue.get(history_key),
                    after_rows=written_issue.get(history_key),
                    before_other=before_issue.get(other_key),
                    after_other=written_issue.get(other_key),
                    before_replies=before_issue.get("replyReviews"),
                    after_replies=written_issue.get("replyReviews"),
                    workflow_audit_id=self.captured.get("workflow_audit_id"),
                    issue_id=self.scope.records.get("issue_id"),
                    store_id=self.captured.get("issue_store_id"),
                    expected_actor=self.scope.account_ids.get("primary"),
                    expected_correlation_id=correlation_id,
                    expected_reason=_operations_transition_reason(op_action, op_body),
                )
                meta_ok = (
                    audit_meta.get("issueId") == self.scope.records.get("issue_id")
                    and audit_meta.get("actionType") == op_action
                    and audit_meta.get("workflowAuditId") == self.captured.get("workflow_audit_id")
                    and _nonempty_str(rec_hash)
                    and audit_meta.get("reviewRecordHash") == rec_hash
                )
                if not self.result.check(
                    rec_ok and meta_ok and rec is not None,
                    "write:transition:review_record",
                    "StoreOps transition response must bind workflowAuditId, auditEventId, actorSubjectId and reviewRecordHash",
                    "business-write",
                ):
                    return False
                assert rec is not None and rec_hash is not None
                self.captured["transition_audit_event_id"] = rec["auditEventId"]
                self.result.captured["transition_audit_event_id"] = rec["auditEventId"]
                self.captured["transition_review_record_hash"] = rec_hash
                self.result.captured["transition_review_record_hash"] = rec_hash
            if price_act in PRICEOPS_RESULTS:
                computed = copy.deepcopy(priceops_written_result(price_act, payload))
                if not self.result.check(
                    priceops_result_record_valid(
                        computed,
                        action=price_act,
                        before_state=_as_dict(_as_dict(self.result.before).get("state")),
                        plan_id=self.scope.records.get("plan_id"),
                        expected_actor=self.scope.account_ids.get("primary"),
                        correlation_id=correlation_id,
                    ),
                    "write:price_action:result",
                    f"{price_act} reply must carry one new complete "
                    f"{PRICEOPS_RESULTS[price_act][0]} for this plan's items",
                    "business-write",
                ):
                    return False
                self.result.captured["price_action_result"] = computed
            if price_act == "approve":
                approve_body = _as_dict(_as_dict(self.scope.writes.get("price_action")).get("body"))
                record = {key: payload.get(key) for key in PRICEOPS_APPROVAL_FIELDS}
                if not self.result.check(
                    priceops_approval_record_valid(
                        record,
                        decision=approve_body.get("decision"),
                        plan_id=self.scope.records.get("plan_id"),
                        expected_actor=self.scope.account_ids.get("primary"),
                        expected_reason=approve_body.get("reason"),
                        before_rows=self.before_payload.get("approvals"),
                    ),
                    "write:price_action:approval_record",
                    f"approve response must be one new ApprovalRecord for this plan, approver, "
                    f"decision and reason; served={record!r}",
                    "business-write",
                ):
                    return False
                self.captured["price_decision_id"] = record["decision_id"]
                self.result.captured["price_decision_id"] = record["decision_id"]
                self.result.captured["price_approval_record"] = record
            if self.spec.journey_id == "growth" and step.name == "adlift_job":
                adlift_markers = find_surrogate_values(payload)
                if not self.result.check(
                    not adlift_markers,
                    "write:adlift_job:live",
                    "none" if not adlift_markers else f"surrogatePaths={adlift_markers[:5]}",
                    "data-binding",
                ):
                    return False
                # The status says which reply this is; the report must agree.
                post_status = payload.get("status")
                post_mode = (
                    ADLIFT_POST_MODES.get(post_status) if isinstance(post_status, str) else None
                )
                reported = payload.get("reports") is not None
                if post_mode is None or reported != (post_mode == ADLIFT_POST_SYNCHRONOUS):
                    return self.result.check(
                        False,
                        "write:adlift_job:sync_result",
                        f"status={post_status!r} reports={'served' if reported else 'none'} "
                        "(expected succeeded with its report, or queued/running without one)",
                        "worker",
                    )
                self._adlift_post = {"post_mode": post_mode, "post_status": post_status}
                if post_mode == ADLIFT_POST_SYNCHRONOUS:
                    sync_errors: list[str] = []
                    expected_campaign_id = self.scope.records.get("campaign_id")
                    raw_post_reports = payload.get("reports")
                    post_campaign_ids = (
                        [item.get("campaign_id") for item in raw_post_reports if isinstance(item, dict)]
                        if isinstance(raw_post_reports, list)
                        else []
                    )
                    post_prov: dict[str, Any] | None = None
                    if (
                        not isinstance(raw_post_reports, list)
                        or len(raw_post_reports) != 1
                        or not isinstance(raw_post_reports[0], dict)
                        or post_campaign_ids != [expected_campaign_id]
                    ):
                        post_count = len(raw_post_reports) if isinstance(raw_post_reports, list) else None
                        sync_errors.append(
                            f"post.reports.count={post_count!r} campaigns={post_campaign_ids!r} "
                            f"(expected exactly 1 report for {expected_campaign_id!r})"
                        )
                    else:
                        authorized_campaign = _as_dict(
                            _as_dict(self.scope.as_receipt().get("authorized_outcomes")).get(
                                "adlift_campaign"
                            )
                        )
                        post_prov, prov_errors = _extract_adlift_report_provenance(
                            raw_post_reports[0],
                            expected_campaign_id=expected_campaign_id,
                            authorized_campaign=authorized_campaign,
                            previous_report_version=self.captured.get("previous_report_version"),
                            prefix="post.reports",
                        )
                        sync_errors.extend(prov_errors)
                        if post_prov is not None and post_prov.get("report_id") == self.captured.get(
                            "previous_report_id"
                        ):
                            sync_errors.append(
                                f"post.reports.report_id={post_prov.get('report_id')!r} matches previous report"
                            )
                    if not self.result.check(
                        not sync_errors and post_prov is not None,
                        "write:adlift_job:sync_result",
                        "complete" if not sync_errors else f"syncErrors={sync_errors}",
                        "worker",
                    ):
                        return False
                    self._adlift_post |= {
                        "post_report_count": len(raw_post_reports),
                        "post_report_campaign_ids": post_campaign_ids,
                        "post_report_provenance": post_prov,
                    }
            if self.spec.journey_id == "expansion" and step.name == "solve":
                solve_markers = [
                    *find_surrogate_values(payload),
                    *find_netplan_simulated_lease_markers(payload),
                ]
                if not self.result.check(
                    not solve_markers,
                    "write:solve:live_lease_provenance",
                    "none"
                    if not solve_markers
                    else f"simulatedLeaseOrSurrogatePaths={solve_markers[:5]}",
                    "data-binding",
                ):
                    return False
                job_obj = _as_dict(dig(payload, "store.netPlanJob"))
                proj_row = _as_dict(
                    dig(payload, self.path_of("store.netPlanScenarios[id={record.scenario_id}]"))
                )
                job_status = _normalized_netplan_solver_status(job_obj.get("status"))
                row_solver_status = _normalized_netplan_solver_status(proj_row.get("solverStatus"))
                job_solver_version = job_obj.get("solverVersion")
                row_solver_version = proj_row.get("solverVersion")
                proj_modelled = _nonempty_string_list(proj_row.get("modelledConstraintClasses"))
                proj_unmodelled = _nonempty_string_list(proj_row.get("unmodelledConstraintClasses"))
                proj_problems: list[str] = []
                if dig(payload, "store.status") != "netplanreview":
                    proj_problems.append(
                        f"store.status={dig(payload, 'store.status')!r} (expected 'netplanreview')"
                    )
                if job_status is None:
                    proj_problems.append(f"store.netPlanJob.status={job_obj.get('status')!r}")
                if job_obj.get("modelVersion") != self.captured.get("scenario_model_version"):
                    proj_problems.append(
                        f"store.netPlanJob.modelVersion={job_obj.get('modelVersion')!r}"
                    )
                if job_obj.get("featureVersion") != self.captured.get("scenario_feature_version"):
                    proj_problems.append(
                        f"store.netPlanJob.featureVersion={job_obj.get('featureVersion')!r}"
                    )
                if not _nonempty_str(job_solver_version) or job_solver_version != NETPLAN_PRODUCTION_SOLVER_VERSION:
                    proj_problems.append(
                        f"store.netPlanJob.solverVersion={job_solver_version!r} (expected {NETPLAN_PRODUCTION_SOLVER_VERSION!r})"
                    )
                if proj_row.get("isStale") is not False:
                    proj_problems.append(f"isStale={proj_row.get('isStale')!r}")
                if proj_row.get("isInfeasible") is not False:
                    proj_problems.append(f"isInfeasible={proj_row.get('isInfeasible')!r}")
                if row_solver_status is None or row_solver_status != job_status:
                    proj_problems.append(
                        f"solverStatus={proj_row.get('solverStatus')!r} (job={job_status!r})"
                    )
                if not _nonempty_str(row_solver_version) or row_solver_version != job_solver_version:
                    proj_problems.append(
                        f"row.solverVersion={row_solver_version!r} (job={job_solver_version!r})"
                    )
                if proj_modelled is None or self.scope.records.get("modelled_class") not in proj_modelled:
                    proj_problems.append(
                        f"modelledConstraintClasses={proj_row.get('modelledConstraintClasses')!r}"
                    )
                if proj_unmodelled is None or self.scope.records.get("unmodelled_class") not in proj_unmodelled:
                    proj_problems.append(
                        f"unmodelledConstraintClasses={proj_row.get('unmodelledConstraintClasses')!r}"
                    )
                linked = dig(payload, "store.canonicalNetPlanScenarioIds")
                if linked != [self.scope.records.get("scenario_id")]:
                    proj_problems.append(f"store.canonicalNetPlanScenarioIds={linked!r}")
                # The native row repeats its disclosure in both spellings.
                for alias, classes in (
                    ("modelled_constraint_classes", proj_modelled),
                    ("unmodelled_constraint_classes", proj_unmodelled),
                ):
                    if alias in proj_row and proj_row[alias] != classes:
                        proj_problems.append(f"{alias}={proj_row[alias]!r} (expected {classes!r})")
                if not self.result.check(
                    not proj_problems,
                    "write:solve:projection_validity",
                    "valid" if not proj_problems else "; ".join(proj_problems),
                    "disclosure",
                ):
                    return False
                wf_audit = payload.get("auditEvent")
                wf_problems: list[str] = []
                if not isinstance(wf_audit, dict):
                    wf_problems.append(f"auditEvent={wf_audit!r} (expected object)")
                else:
                    if not _nonempty_str(wf_audit.get("id")):
                        wf_problems.append(f"auditEvent.id={wf_audit.get('id')!r}")
                    if wf_audit.get("action") != "rebalance.netplan.solved":
                        wf_problems.append(f"auditEvent.action={wf_audit.get('action')!r}")
                    if wf_audit.get("targetType") != "rebalanceStore":
                        wf_problems.append(f"auditEvent.targetType={wf_audit.get('targetType')!r}")
                    if wf_audit.get("targetId") != self.scope.records.get("rebalance_store_id"):
                        wf_problems.append(f"auditEvent.targetId={wf_audit.get('targetId')!r}")
                    if wf_audit.get("correlationId") != correlation_id:
                        wf_problems.append(f"auditEvent.correlationId={wf_audit.get('correlationId')!r}")
                    wf_meta = wf_audit.get("metadata")
                    if not isinstance(wf_meta, dict):
                        wf_problems.append(f"auditEvent.metadata={wf_meta!r} (expected object)")
                    else:
                        if wf_meta.get("scenarioId") != self.scope.records.get("scenario_id"):
                            wf_problems.append(
                                f"auditEvent.metadata.scenarioId={wf_meta.get('scenarioId')!r} "
                                f"(expected {self.scope.records.get('scenario_id')!r})"
                            )
                        if _normalized_netplan_solver_status(wf_meta.get("solverStatus")) != job_status:
                            wf_problems.append(
                                f"auditEvent.metadata.solverStatus={wf_meta.get('solverStatus')!r} "
                                f"(expected {job_status!r})"
                            )
                        if (
                            wf_meta.get("solverVersion") != job_solver_version
                            or wf_meta.get("solverVersion") != NETPLAN_PRODUCTION_SOLVER_VERSION
                        ):
                            wf_problems.append(
                                f"auditEvent.metadata.solverVersion={wf_meta.get('solverVersion')!r} "
                                f"(expected {job_solver_version!r})"
                            )
                if not self.result.check(
                    not wf_problems,
                    "write:solve:workflow_audit",
                    "valid" if not wf_problems else "; ".join(wf_problems),
                    "audit",
                ):
                    return False
                solve_capture = {
                    "solve_workflow_audit_id": wf_audit["id"],
                    "solve_solver_status": job_status,
                    "solve_model_version": job_obj.get("modelVersion"),
                    "solve_feature_version": job_obj.get("featureVersion"),
                    "solve_solver_version": job_solver_version,
                    "solve_is_stale": False,
                    "solve_is_infeasible": False,
                    "solve_modelled_classes": proj_modelled,
                    "solve_unmodelled_classes": proj_unmodelled,
                    "solve_lease_provenance": copy.deepcopy(proj_row.get("leaseDataProvenance")),
                }
                self.captured.update(solve_capture)
                self.result.captured.update(solve_capture)
                canonical, _ = self.send(self.spec.read, label="fresh-solve")
                if not canonical.failed and canonical.status == 200:
                    canonical_lease_markers = find_netplan_simulated_lease_markers(canonical.payload)
                    if not self.result.check(
                        not canonical_lease_markers,
                        "write:solve:live_lease_provenance",
                        "none"
                        if not canonical_lease_markers
                        else f"simulatedLeasePaths={canonical_lease_markers[:5]}",
                        "data-binding",
                    ):
                        return False
                    if not self.bind_record(canonical.payload, stage="readback", step_name="solve_readback"):
                        return False
                completed_at = self.captured.get("solve_completed_at")
                selected_candidate = canonical.payload.get("selected_candidate_id")
                before_approval_ids = _netplan_approval_ids(self.before_payload.get("approvals"))
                solved_approval_ids = _netplan_approval_ids(canonical.payload.get("approvals"))
                before_history = self.before_payload.get("status_history")
                solved_history = canonical.payload.get("status_history")
                outcomes = _as_dict(self.scope.as_receipt().get("authorized_outcomes"))
                if not self.result.check(
                    not canonical.failed and canonical.status == 200
                    and not find_surrogate_values(canonical.payload)
                    and canonical.payload.get("status") == "solved"
                    and canonical.payload.get("correlation_id") == self.before_payload.get("correlation_id")
                    and _netplan_options_by_entity_valid(
                        canonical.payload.get("options_by_entity"),
                        self.scope.records.get("rebalance_store_id"),
                    )
                    and canonical.payload.get("options_by_entity")
                    == self.before_payload.get("options_by_entity")
                    and dig(canonical.payload, "solve.is_stale") is False
                    and (selected_candidate is None or selected_candidate == self.scope.records.get("scenario_id"))
                    and dig(canonical.payload, "solve.scenario_id") == self.scope.records.get("scenario_id")
                    and _nonempty_str(self.captured.get("scenario_model_version"))
                    and canonical.payload.get("model_version") == self.captured.get("scenario_model_version")
                    and dig(canonical.payload, "solve.model_version") == self.captured.get("scenario_model_version")
                    and canonical.payload.get("feature_version") == self.captured.get("scenario_feature_version")
                    and canonical.payload.get("solver_version") == self.captured.get("scenario_solver_version")
                    and _netplan_solve_result_and_engine_ok(
                        _as_dict(canonical.payload.get("solve")),
                        expected_solver_status=self.captured.get("solve_solver_status"),
                        expected_solver_version=self.captured.get("solve_solver_version"),
                        expected_model_version=self.captured.get("scenario_model_version"),
                        expected_feature_version=self.captured.get("scenario_feature_version"),
                        expected_modelled_classes=self.captured.get("solve_modelled_classes"),
                        expected_unmodelled_classes=self.captured.get("solve_unmodelled_classes"),
                        expected_execution_mode=NETPLAN_PRODUCTION_EXECUTION_MODE,
                        expected_authoritative_contract_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
                        expected_authoritative_status=self.captured.get("solve_solver_status"),
                    )
                    and _netplan_solve_timestamp_fresh(
                        completed_at,
                        before_solved_at=dig(self.before_payload, "solve.solved_at"),
                        previous_completed_at=self.captured.get("previous_solve_completed_at"),
                    )
                    and before_approval_ids is not None
                    and solved_approval_ids == before_approval_ids
                    and netplan_status_history_valid(
                        stage="solved",
                        before_history=before_history,
                        solved_history=solved_history,
                        scenario_correlation_id=self.before_payload.get("correlation_id"),
                        primary_actor=self.scope.account_ids.get("primary"),
                        solve_reason_digest=outcomes.get("solve_reason_digest"),
                        solve_completed_at=completed_at,
                    )
                    and dig(canonical.payload, "solve.solved_at") == completed_at,
                    "write:solve:fresh_projection", "projection must match this fresh canonical solve",
                    "disclosure",
                ):
                    return False
                exec_meta = _as_dict(dig(canonical.payload, "solve.execution_metadata"))
                auth_engine = _as_dict(_as_dict(exec_meta.get("engines")).get("authoritative"))
                exec_capture = {
                    "solve_execution_mode": exec_meta.get("mode"),
                    "solve_authoritative_contract_version": auth_engine.get("contract_version"),
                    "solve_authoritative_status": _normalized_netplan_solver_status(
                        auth_engine.get("status")
                    ),
                }
                self.captured.update(exec_capture)
                self.result.captured.update(exec_capture)
                if not self.result.check(
                    netplan_disclosure_ready(
                        _as_dict(canonical.payload),
                        self.scope.records,
                        self.scope.tenant_id,
                        require_selected_candidate=False,
                    )
                    and all(dig(canonical.payload, f"approval_disclosure_readiness.{key}") == dig(self.before_payload, f"approval_disclosure_readiness.{key}")
                            for key in ("solver_problem_hash", "selected_candidate_id", "policy_version_id", "requires_acknowledgement", "acknowledgement_id")),
                    "write:solve:existing_disclosure_still_valid",
                    "fresh solve must retain the exact existing disclosure prerequisite; never create an acknowledgement or continue to approval after invalidation",
                    "named-approval",
                ):
                    return False
                self.result.captured["solve_completed_at"] = completed_at
                self.result.captured["solved_approvals"] = copy.deepcopy(
                    canonical.payload["approvals"]
                )
                self.result.captured["solved_history"] = copy.deepcopy(
                    canonical.payload["status_history"]
                )
            if self.spec.journey_id == "expansion" and step.name == "submit":
                submit_markers = [
                    *find_surrogate_values(payload),
                    *find_netplan_simulated_lease_markers(payload),
                ]
                if not self.result.check(
                    not submit_markers,
                    "write:submit:live_lease_provenance",
                    "none"
                    if not submit_markers
                    else f"simulatedLeaseOrSurrogatePaths={submit_markers[:5]}",
                    "data-binding",
                ):
                    return False
                outcomes = _as_dict(self.scope.as_receipt().get("authorized_outcomes"))
                if (
                    ("feature_version" in payload and payload.get("feature_version") != self.captured.get("scenario_feature_version"))
                    or ("solver_version" in payload and payload.get("solver_version") != self.captured.get("scenario_solver_version"))
                    or (
                        "status_history" in payload
                        and not netplan_status_history_valid(
                            stage="submitted",
                            before_history=self.before_payload.get("status_history"),
                            solved_history=self.result.captured.get("solved_history"),
                            submitted_history=payload.get("status_history"),
                            scenario_correlation_id=self.before_payload.get("correlation_id"),
                            primary_actor=self.scope.account_ids.get("primary"),
                            solve_reason_digest=outcomes.get("solve_reason_digest"),
                            solve_completed_at=self.captured.get("solve_completed_at"),
                            submit_reason_digest=outcomes.get("submit_reason_digest"),
                        )
                    )
                    or (
                        "options_by_entity" in payload
                        and (
                            not _netplan_options_by_entity_valid(
                                payload.get("options_by_entity"),
                                self.scope.records.get("rebalance_store_id"),
                            )
                            or payload.get("options_by_entity")
                            != self.before_payload.get("options_by_entity")
                        )
                    )
                    or (
                        isinstance(payload.get("solve"), dict)
                        and not _netplan_solve_result_and_engine_ok(
                            payload["solve"],
                            expected_solver_status=self.captured.get("solve_solver_status"),
                            expected_solver_version=self.captured.get("solve_solver_version"),
                            expected_model_version=self.captured.get("scenario_model_version"),
                            expected_feature_version=self.captured.get("scenario_feature_version"),
                            expected_modelled_classes=self.captured.get("solve_modelled_classes"),
                            expected_unmodelled_classes=self.captured.get("solve_unmodelled_classes"),
                            expected_execution_mode=self.captured.get("solve_execution_mode"),
                            expected_authoritative_contract_version=self.captured.get(
                                "solve_authoritative_contract_version"
                            ),
                            expected_authoritative_status=self.captured.get(
                                "solve_authoritative_status"
                            ),
                        )
                    )
                ):
                    self.result.check(
                        False,
                        "write:submit:fresh_projection",
                        "submit response solve result, versions or disclosure classes do not match canonical solve",
                        "disclosure",
                    )
                    return False
                submitted, _ = self.send(self.spec.read, label="fresh-submit")
                if not submitted.failed and submitted.status == 200:
                    submitted_lease_markers = find_netplan_simulated_lease_markers(submitted.payload)
                    if not self.result.check(
                        not submitted_lease_markers,
                        "write:submit:live_lease_provenance",
                        "none"
                        if not submitted_lease_markers
                        else f"simulatedLeasePaths={submitted_lease_markers[:5]}",
                        "data-binding",
                    ):
                        return False
                    if not self.bind_record(submitted.payload, stage="readback", step_name="submit_readback"):
                        return False
                completed_at = self.captured.get("solve_completed_at")
                solved_approval_ids = _netplan_approval_ids(
                    self.result.captured.get("solved_approvals")
                )
                submitted_approval_ids = _netplan_approval_ids(submitted.payload.get("approvals"))
                before_history = self.before_payload.get("status_history")
                submitted_history = submitted.payload.get("status_history")
                if not self.result.check(
                    not submitted.failed
                    and submitted.status == 200
                    and not find_surrogate_values(submitted.payload)
                    and submitted.payload.get("status") == "pending_approval"
                    and submitted.payload.get("correlation_id") == self.before_payload.get("correlation_id")
                    and _netplan_options_by_entity_valid(
                        submitted.payload.get("options_by_entity"),
                        self.scope.records.get("rebalance_store_id"),
                    )
                    and submitted.payload.get("options_by_entity")
                    == self.before_payload.get("options_by_entity")
                    and submitted.payload.get("selected_candidate_id") == self.scope.records.get("scenario_id")
                    and dig(submitted.payload, "solve.is_stale") is False
                    and dig(submitted.payload, "solve.scenario_id") == self.scope.records.get("scenario_id")
                    and _nonempty_str(self.captured.get("scenario_model_version"))
                    and submitted.payload.get("model_version") == self.captured.get("scenario_model_version")
                    and dig(submitted.payload, "solve.model_version") == self.captured.get("scenario_model_version")
                    and submitted.payload.get("feature_version") == self.captured.get("scenario_feature_version")
                    and submitted.payload.get("solver_version") == self.captured.get("scenario_solver_version")
                    and _netplan_solve_result_and_engine_ok(
                        _as_dict(submitted.payload.get("solve")),
                        expected_solver_status=self.captured.get("solve_solver_status"),
                        expected_solver_version=self.captured.get("solve_solver_version"),
                        expected_model_version=self.captured.get("scenario_model_version"),
                        expected_feature_version=self.captured.get("scenario_feature_version"),
                        expected_modelled_classes=self.captured.get("solve_modelled_classes"),
                        expected_unmodelled_classes=self.captured.get("solve_unmodelled_classes"),
                        expected_execution_mode=self.captured.get("solve_execution_mode"),
                        expected_authoritative_contract_version=self.captured.get(
                            "solve_authoritative_contract_version"
                        ),
                        expected_authoritative_status=self.captured.get(
                            "solve_authoritative_status"
                        ),
                    )
                    and _nonempty_str(completed_at)
                    and dig(submitted.payload, "solve.solved_at") == completed_at
                    and netplan_disclosure_ready(
                        _as_dict(submitted.payload),
                        self.scope.records,
                        self.scope.tenant_id,
                        require_selected_candidate=True,
                    )
                    and solved_approval_ids is not None
                    and submitted_approval_ids == solved_approval_ids
                    and netplan_status_history_valid(
                        stage="submitted",
                        before_history=before_history,
                        solved_history=self.result.captured.get("solved_history"),
                        submitted_history=submitted_history,
                        scenario_correlation_id=self.before_payload.get("correlation_id"),
                        primary_actor=self.scope.account_ids.get("primary"),
                        solve_reason_digest=outcomes.get("solve_reason_digest"),
                        solve_completed_at=completed_at,
                        submit_reason_digest=outcomes.get("submit_reason_digest"),
                    )
                    and all(
                        dig(submitted.payload, f"approval_disclosure_readiness.{key}")
                        == dig(self.before_payload, f"approval_disclosure_readiness.{key}")
                        for key in (
                            "solver_problem_hash",
                            "selected_candidate_id",
                            "policy_version_id",
                            "requires_acknowledgement",
                            "acknowledgement_id",
                        )
                    ),
                    "write:submit:fresh_projection",
                    "submitted scenario readback must bind pending_approval, selected candidate, solve metadata and disclosure before decide",
                    "durable-readback",
                ):
                    return False
                self.result.captured["submitted_approvals"] = copy.deepcopy(
                    submitted.payload["approvals"]
                )
                self.result.captured["submitted_history"] = copy.deepcopy(
                    submitted.payload["status_history"]
                )
            if self.spec.journey_id == "expansion" and step.name == "decide":
                decide_markers = [
                    *find_surrogate_values(payload),
                    *find_netplan_simulated_lease_markers(payload),
                ]
                if not self.result.check(
                    not decide_markers,
                    "write:decide:live_lease_provenance",
                    "none"
                    if not decide_markers
                    else f"simulatedLeaseOrSurrogatePaths={decide_markers[:5]}",
                    "data-binding",
                ):
                    return False
                approval_record = {
                    key: copy.deepcopy(value)
                    for key, value in payload.items()
                    if key not in {"audit_event_id", "correlation_id"}
                }
                outcomes = _as_dict(self.scope.as_receipt().get("authorized_outcomes"))
                if not self.result.check(
                    netplan_approval_record_valid(
                        approval_record,
                        scenario_id=self.scope.records.get("scenario_id"),
                        approver=self.scope.account_ids.get("approver"),
                        approval_ref=self.scope.approval_ref,
                        expected_reason_digest=outcomes.get("approval_reason_digest"),
                        modelled_classes=self.captured.get("solve_modelled_classes"),
                        unmodelled_classes=self.captured.get("solve_unmodelled_classes"),
                        disclosure=_as_dict(self.before_payload.get("approval_disclosure_readiness")),
                    ),
                    "write:decide:approval_record",
                    "approval response must carry the verified named approval and this solve's "
                    f"disclosure; authentic={payload.get('authentic_approval_verified')!r} "
                    f"modelled={payload.get('modelled_constraint_classes')!r} "
                    f"unmodelled={payload.get('unmodelled_constraint_classes')!r}",
                    "disclosure",
                ):
                    return False
                self.result.captured["decide_approval_record"] = approval_record
            for check in self.spec.ui_checks:
                if check.after_write == step.name and not self.run_ui_check(check):
                    return False
        return True

    def run_ui_check(self, check: UiCheckSpec) -> bool:
        variables = self.variables()
        path = render(check.url, variables, quote=True)
        steps = [
            {
                "action": step.action,
                "selector": render(step.selector, variables, quote=False),
                "text": render(step.text, variables, quote=False) if step.text else "",
            }
            for step in check.steps
        ]
        assert self.ui_driver is not None  # ui_ready() proved it before arming
        outcome = self.ui_driver.run(
            check=check.name,
            web_origin=self.origin,
            path=path,
            credential=self.credentials[check.actor],
            assertions=steps,
        )
        passed = outcome.status == STATUS_PASSED and outcome.exit_code == 0
        self.result.ui_checks.append(
            {
                "name": check.name,
                "after_write": check.after_write,
                "actor": check.actor,
                "subject": self.scope.actors.get(check.actor),
                "url": path,
                "steps": steps,
                "program": LIVE_UI_PROGRAM,
                "command": list(outcome.command),
                "exit_code": outcome.exit_code,
                "status": STATUS_PASSED if passed else outcome.status,
                "detail": outcome.detail[-300:],
            }
        )
        return self.result.check(
            passed,
            f"ui:{check.name}",
            f"status={outcome.status} exit={outcome.exit_code} {outcome.detail[-200:]}",
            "web" if outcome.status == STATUS_BLOCKED else "disclosure",
        )

    def await_job(self) -> bool:
        job = self.spec.job
        if job is None:
            return True
        deadline = self.monotonic() + self.job_deadline_seconds
        status = ""
        payload: dict[str, Any] = {}
        while True:
            response, _ = self.send(
                Step("job_status", "GET", job.path, actor=job.actor), label="job"
            )
            payload = response.payload if not response.failed and response.status == 200 else {}
            status = str(dig(payload, job.status_path) or "").lower()
            if status in {"succeeded", "failed", "cancelled"} or self.monotonic() >= deadline:
                break
            self.sleep(self.poll_interval_seconds)
        ref: dict[str, Any] = {
            "job_id": self.captured.get(job.id_capture),
            "status": status or None,
            # What the poll actually served, beside the id the POST returned.
            "readback": self._served_bindings(payload, job.result_bindings),
            **copy.deepcopy(self._adlift_post),
        }
        post_report = self._adlift_post.get("post_report_provenance")
        self.result.job_refs.append(ref)
        if not self.result.check(
            status == "succeeded",
            "job:terminal_succeeded",
            f"status={status or '<missing>'}",
            "worker",
        ):
            return False
        missing = self._missing(payload, job.result_required)
        empty = self._empty_lists(payload, job.result_nonempty)
        mismatched = self._mismatches(payload, job.result_bindings)
        expected_campaign_id = self.scope.records.get("campaign_id")
        raw_reports = payload.get("reports")
        job_report_count = len(raw_reports) if isinstance(raw_reports, list) else None
        job_report_campaign_ids = (
            [item.get("campaign_id") for item in raw_reports if isinstance(item, dict)]
            if isinstance(raw_reports, list)
            else []
        )
        report: dict[str, Any] | None = None
        if job.result_read is not None:
            if (
                not isinstance(raw_reports, list)
                or len(raw_reports) != 1
                or not isinstance(raw_reports[0], dict)
                or job_report_campaign_ids != [expected_campaign_id]
            ):
                mismatched.append(
                    f"reports.count={job_report_count!r} campaigns={job_report_campaign_ids!r} "
                    f"(expected exactly 1 report for {expected_campaign_id!r})"
                )
            else:
                report = raw_reports[0]
        authorized_campaign = (
            _as_dict(_as_dict(self.scope.as_receipt().get("authorized_outcomes")).get("adlift_campaign"))
            if self.spec.journey_id == "growth"
            else {}
        )
        previous_report_version = self.captured.get("previous_report_version")
        job_prov: dict[str, Any] | None = None
        if job.result_read is not None and report is not None and not missing and not empty:
            job_prov, job_prov_errors = _extract_adlift_report_provenance(
                report,
                expected_campaign_id=expected_campaign_id,
                authorized_campaign=authorized_campaign,
                previous_report_version=previous_report_version,
                prefix="reports",
            )
            mismatched.extend(job_prov_errors)
            if (
                post_report is not None
                and job_prov is not None
                and not _same_json(job_prov, post_report)
            ):
                mismatched.append(
                    "job report provenance differs from synchronous POST /adlift/incrementality-jobs report"
                )
        adlift_report_id = dig(report, "report_id") if report is not None else None
        if not self.result.check(
            not missing and not empty and not mismatched,
            "job:business_result",
            (
                "result present"
                if not (missing or empty or mismatched)
                else f"missing={missing} emptyLists={empty} mismatched={mismatched}"
            ),
            "worker",
        ):
            return False
        if job.result_read is None:
            return True
        ref["job_report_count"] = job_report_count
        ref["job_report_campaign_ids"] = job_report_campaign_ids
        if job_prov is not None:
            ref["job_report_provenance"] = job_prov
        self.captured["adlift_report_id"] = adlift_report_id
        self.result.captured["adlift_report_id"] = adlift_report_id
        result, _ = self.send(job.result_read, label="job-result")
        result_payload = result.payload if not result.failed else {}
        markers = find_surrogate_values(result_payload)
        missing = self._missing(result_payload, job.result_read_required)
        mismatched = self._mismatches(result_payload, job.result_read_bindings)
        ref["result_readback"] = self._served_bindings(result_payload, job.result_read_bindings)
        result_id = dig(result_payload, job.result_id_path) if job.result_id_path else None
        durable_prov: dict[str, Any] | None = None
        if not result.failed and result.status == 200 and not missing:
            durable_prov, durable_errors = _extract_adlift_report_provenance(
                result_payload,
                expected_campaign_id=expected_campaign_id,
                authorized_campaign=authorized_campaign,
                previous_report_version=previous_report_version,
                prefix="durable",
            )
            mismatched.extend(durable_errors)
            if job_prov is not None and durable_prov != job_prov:
                mismatched.append("durable report provenance differs from job report provenance")
            if post_report is not None and not _same_json(durable_prov, post_report):
                mismatched.append("durable report provenance differs from synchronous POST report provenance")
        prev_id = (
            self.captured.get(job.previous_result_capture) if job.previous_result_capture else None
        )
        if job.previous_result_capture:
            self.result.captured[job.previous_result_capture] = prev_id
        ref["result_id"] = result_id
        ref["previous_result_id"] = prev_id
        ref["previous_report_version"] = previous_report_version
        if durable_prov is not None:
            ref["report_version"] = durable_prov["report_version"]
            ref["report_sha256"] = durable_prov["report_sha256"]
            ref["campaign_id"] = durable_prov["campaign_id"]
            ref["model_version"] = durable_prov["model_version"]
            ref["feature_version"] = durable_prov["feature_version"]
            ref["estimator_execution_mode"] = durable_prov["estimator_execution_mode"]
            ref["estimator_library"] = durable_prov["estimator_library"]
            ref["estimator_library_version"] = durable_prov["estimator_library_version"]
            ref["estimator_model_version"] = durable_prov["estimator_model_version"]
            ref["source_snapshot_ids"] = durable_prov["source_snapshot_ids"]
            ref["treatment_store_ids"] = durable_prov["treatment_store_ids"]
            ref["control_store_ids"] = durable_prov["control_store_ids"]
            ref["matched_controls"] = durable_prov["matched_controls"]
            ref["report_card_treatment_stores"] = durable_prov["report_card_treatment_stores"]
            ref["report_card_control_stores"] = durable_prov["report_card_control_stores"]
            ref["generated_at"] = durable_prov["generated_at"]
        ref["campaign_configuration_revision"] = authorized_campaign.get("campaign_configuration_revision")
        ref["declared_data_version"] = authorized_campaign.get("declared_data_version")
        result_report_version = durable_prov["report_version"] if durable_prov is not None else None
        version_advanced = (
            type(previous_report_version) is int
            and previous_report_version >= 1
            and type(result_report_version) is int
            and result_report_version > previous_report_version
        )
        fresh = (
            _nonempty_str(result_id)
            and (_nonempty_str(prev_id) if job.previous_result_capture else True)
            and result_id != prev_id
            and version_advanced
        )
        return self.result.check(
            not result.failed
            and result.status == 200
            and not markers
            and not missing
            and not mismatched
            and fresh,
            "job:durable_result",
            (
                f"status={result.status} missing={missing} mismatched={mismatched} "
                f"newResult={fresh} surrogatePaths={markers[:5] if markers else 'none'}"
            ),
            "data-binding" if markers else "durable-readback",
        )

    def verify_written_outcome(self, payload: Mapping[str, Any]) -> bool:
        """Require THIS write's new durable record, not concurrent list changes."""
        journey = self.spec.journey_id
        if journey == "operations":
            write = _as_dict(self.scope.writes.get("transition"))
            op_action = str(write.get("action") or "")
            op_body = _as_dict(write.get("body"))
            before = _as_dict(self.identity(self.before_payload)).get("state", {})
            after = _as_dict(self.identity(payload)).get("state", {})
            written_payload = self.write_responses.get("transition", {})
            written_identity = self.identity(written_payload)
            written = _as_dict(written_identity).get("state", {})
            before_core = {k: before.get(k) for k in OPERATIONS_CORE_KEYS}
            written_core = {k: written.get(k) for k in OPERATIONS_CORE_KEYS}
            after_core = {k: after.get(k) for k in OPERATIONS_CORE_KEYS}
            expected_core = operations_expected_state(before_core, op_action, op_body)
            captured_store = self.captured.get("issue_store_id")
            same_store = (
                _nonempty_str(captured_store)
                and before.get("issue.storeId") == written.get("issue.storeId") == after.get("issue.storeId") == captured_store
            )
            same_tenant = (
                _canonical_uuid(dig(written_payload, "issue.tenantId")) == self.scope.tenant_id
                and _canonical_uuid(dig(payload, "issue.tenantId")) == self.scope.tenant_id
            )
            history_key = "issue.outcomeReviews" if op_action == "outcome" else "issue.workflowRecords"
            other_key = "issue.workflowRecords" if op_action == "outcome" else "issue.outcomeReviews"
            rec_ok, rec, rec_hash = _operations_workflow_record_valid(
                action=op_action,
                before_rows=before.get(history_key),
                after_rows=after.get(history_key),
                written_rows=written.get(history_key),
                before_other=before.get(other_key),
                after_other=after.get(other_key),
                written_other=written.get(other_key),
                before_replies=before.get("issue.replyReviews"),
                after_replies=after.get("issue.replyReviews"),
                written_replies=written.get("issue.replyReviews"),
                workflow_audit_id=self.captured.get("workflow_audit_id"),
                expected_audit_event_id=self.captured.get("transition_audit_event_id"),
                issue_id=self.scope.records.get("issue_id"),
                store_id=captured_store,
                expected_actor=self.scope.account_ids.get("primary"),
                expected_correlation_id=self.result.correlation_ids.get("transition"),
                expected_reason=_operations_transition_reason(op_action, op_body),
            )
            audit_meta = _as_dict(_as_dict(written_payload.get("auditEvent")).get("metadata"))
            hash_bound = (
                rec_ok
                and rec is not None
                and _nonempty_str(rec_hash)
                and rec_hash == self.captured.get("transition_review_record_hash")
                and audit_meta.get("workflowAuditId") == self.captured.get("workflow_audit_id")
                and audit_meta.get("reviewRecordHash") == rec_hash
            )
            return self.result.check(
                written_identity is not None
                and written_identity.get("record_id") == self.scope.records.get("issue_id")
                and same_store
                and same_tenant
                and after_core == written_core == expected_core
                and after_core != before_core
                and hash_bound,
                "readback:transition_outcome", "durable StoreOps outcome must match the authorized action and write response", "durable-readback",
            )
        if journey == "growth":
            before_state = _as_dict(self.identity(self.before_payload)).get("state", {})
            after_state = _as_dict(self.identity(payload)).get("state", {})
            outcomes = _as_dict(self.scope.as_receipt().get("authorized_outcomes"))
            action = str(_as_dict(self.scope.writes.get("price_action")).get("action") or "")
            valid = priceops_outcome_valid(
                before_state,
                after_state,
                action=action,
                expected_actor=self.scope.account_ids.get("primary"),
                expected_reason=outcomes.get("price_action_reason"),
                decision=outcomes.get("price_action_decision"),
                correlation_id=self.result.correlation_ids.get("price_action"),
            )
            valid = valid and priceops_approvals_valid(
                before_state,
                after_state,
                action=action,
                decision=outcomes.get("price_action_decision"),
                plan_id=self.scope.records.get("plan_id"),
                expected_actor=self.scope.account_ids.get("primary"),
                expected_reason=outcomes.get("price_action_reason"),
                written_record=self.result.captured.get("price_approval_record"),
            )
            valid = valid and priceops_result_valid(
                before_state,
                after_state,
                action=action,
                plan_id=self.scope.records.get("plan_id"),
                expected_actor=self.scope.account_ids.get("primary"),
                correlation_id=self.result.correlation_ids.get("price_action"),
                written_result=self.result.captured.get("price_action_result"),
            )
            written = _as_dict(self.write_responses.get("price_action"))
            if action in {"submit", "activate"}:
                # These replies also serve the moved plan itself.
                moved = written if action == "submit" else _as_dict(written.get("plan"))
                valid = (
                    valid
                    and _canonical_uuid(moved.get("tenant_id")) == self.scope.tenant_id
                    and moved.get("plan_id") == self.scope.records.get("plan_id")
                    and all(
                        _same_json(moved.get(key), after_state.get(key))
                        for key in ("status", "status_history", "items")
                    )
                )
            return self.result.check(
                valid,
                "readback:price_action_outcome",
                "durable PriceOps plan transition, computed result, approvals and status_history must match the authorized action, its reply, decision, reason and correlation",
                "durable-readback",
            )
        if journey == "governance":
            identifier = self.captured.get("decision_id")
            written = _as_dict(self.write_responses.get("decision", {}).get("decision"))
            rows = payload.get("decisions")
            matches = [row for row in rows if row.get("id") == identifier] if _object_rows(rows) else []
            old = self.before_payload.get("decisions")
            fresh = _present(identifier) and _object_rows(old) and all(row.get("id") != identifier for row in old)
            keys = ("id", "approvalId", "finalDecision", "reason", "actor", "decidedAt")
            before_approval = _as_dict(dig(self.before_payload, self.path_of("approvals[id={record.approval_id}]")))
            after_approval = _as_dict(dig(payload, self.path_of("approvals[id={record.approval_id}]")))
            before_entity_ref = before_approval.get("entityRef")
            after_entity_ref = after_approval.get("entityRef")
            expected_entity_ref = (
                before_entity_ref.strip()
                if _nonempty_str(before_entity_ref)
                else self.scope.records.get("approval_id")
            )
            entity_ref_bound = (
                after_entity_ref == before_entity_ref
                and (before_entity_ref is None or _nonempty_str(before_entity_ref))
                and expected_entity_ref == self.captured.get("governance_entity_ref")
            )
            same = (
                _object_rows(rows)
                and len(matches) == 1
                and entity_ref_bound
                and all(_present(written.get(key)) and written.get(key) == matches[0].get(key) for key in keys)
            )
            audit = self._domain_audit_row(self.spec.domain_audit) if self.spec.domain_audit else None
            reason = str(_as_dict(_as_dict(self.scope.writes.get("decision")).get("body")).get("reason") or "").strip()
            audited = audit is not None and str(audit.get("reason") or "") == reason
            if audited:
                self.captured["governance_audit_id"] = audit["id"]
                self.result.captured["governance_audit_id"] = audit["id"]
            return self.result.check(
                fresh and same,
                "readback:governance_written_decision",
                "new decision must match this POST's durable id and content",
                "durable-readback",
            ) and self.result.check(
                audited,
                "audit:decision",
                "new governance audit must match scoped actor/action/target/reason",
                "audit",
            )
        if journey not in {"expansion", "franchise"}:
            return True
        is_approval = journey == "expansion"
        capture = "approval_id" if is_approval else "report_id"
        list_key = "approvals" if is_approval else "reports"
        id_key = "approval_id" if is_approval else "reportId"
        write_key = "decide" if is_approval else "report"
        identifier = self.captured.get(capture)
        response = self.write_responses.get(write_key, {})
        written_rows = [response] if is_approval else [response.get("report")]
        durable_rows, before_rows = payload.get(list_key), self.before_payload.get(list_key)
        keys = ("approval_id", "scenario_id", "actor_id", "approval_principal_id", "approval_receipt_id", "decision", "reason", "decided_at", "solver_problem_hash", "selected_candidate_id", "disclosure_policy_version_id") if is_approval else ("reportId", "storeId", "subjectId", "category", "message", "status", "createdAt", "correlationId")
        def matching(rows: Any) -> list[dict[str, Any]]:
            return [row for row in rows if row.get(id_key) == identifier] if _object_rows(rows) else []
        written, durable = matching(written_rows), matching(durable_rows)
        solved_rows = self.result.captured.get("solved_approvals")
        submitted_rows = self.result.captured.get("submitted_approvals")
        if is_approval:
            fresh = netplan_approvals_history_valid(
                before_rows=before_rows,
                solved_rows=solved_rows,
                submitted_rows=submitted_rows,
                after_rows=durable_rows,
                approval_id=identifier,
            )
        else:
            fresh = (
                _present(identifier)
                and _object_rows(before_rows)
                and not matching(before_rows)
            )
        same = _object_rows(durable_rows) and len(written) == len(durable) == 1 and all(
            _present(written[0].get(key)) and written[0].get(key) == durable[0].get(key) for key in keys
        )
        outcomes = _as_dict(self.scope.as_receipt().get("authorized_outcomes"))
        authentic = not is_approval or (
            same
            and payload.get("correlation_id") == self.before_payload.get("correlation_id")
            and netplan_status_history_valid(
                stage="approved",
                before_history=self.before_payload.get("status_history"),
                solved_history=self.result.captured.get("solved_history"),
                submitted_history=self.result.captured.get("submitted_history"),
                after_history=payload.get("status_history"),
                scenario_correlation_id=self.before_payload.get("correlation_id"),
                primary_actor=self.scope.account_ids.get("primary"),
                solve_reason_digest=outcomes.get("solve_reason_digest"),
                solve_completed_at=self.captured.get("solve_completed_at"),
                submit_reason_digest=outcomes.get("submit_reason_digest"),
                approval=durable[0],
                approver_actor=self.scope.account_ids.get("approver"),
            )
            and durable[0].get("authentic_approval_verified") is True
            # POST and GET serialize the same stored ApprovalRecord.
            and _same_json(durable[0], self.result.captured.get("decide_approval_record"))
        )
        if not is_approval:
            authentic = (
                authentic
                and _franchise_reports_in_scope(
                    before_rows,
                    store_id=self.scope.records.get("store_id"),
                    subject_id=self.scope.account_ids.get("primary"),
                )
                and _franchise_reports_in_scope(
                    durable_rows,
                    store_id=self.scope.records.get("store_id"),
                    subject_id=self.scope.account_ids.get("primary"),
                )
            )
        if is_approval:
            proof = _as_dict(payload.get("approval_disclosure_readiness"))
            previous = _as_dict(self.before_payload.get("approval_disclosure_readiness"))
            row = durable[0] if len(durable) == 1 else {}
            solved_at = self.captured.get("solve_completed_at")
            authentic = (
                authentic
                and not find_netplan_simulated_lease_markers(payload)
                and payload.get("status") == "approved"
                and _netplan_options_by_entity_valid(
                    payload.get("options_by_entity"),
                    self.scope.records.get("rebalance_store_id"),
                )
                and payload.get("options_by_entity")
                == self.before_payload.get("options_by_entity")
                and _nonempty_str(solved_at)
                and dig(payload, "solve.solved_at") == solved_at
                and dig(payload, "solve.scenario_id") == self.scope.records.get("scenario_id")
                and _nonempty_str(self.captured.get("scenario_model_version"))
                and payload.get("model_version") == self.captured.get("scenario_model_version")
                and dig(payload, "solve.model_version") == self.captured.get("scenario_model_version")
                and payload.get("feature_version") == self.captured.get("scenario_feature_version")
                and payload.get("solver_version") == self.captured.get("scenario_solver_version")
                and _netplan_solve_result_and_engine_ok(
                    _as_dict(payload.get("solve")),
                    expected_solver_status=self.captured.get("solve_solver_status"),
                    expected_solver_version=self.captured.get("solve_solver_version"),
                    expected_model_version=self.captured.get("scenario_model_version"),
                    expected_feature_version=self.captured.get("scenario_feature_version"),
                    expected_modelled_classes=self.captured.get("solve_modelled_classes"),
                    expected_unmodelled_classes=self.captured.get("solve_unmodelled_classes"),
                    expected_execution_mode=self.captured.get("solve_execution_mode"),
                    expected_authoritative_contract_version=self.captured.get(
                        "solve_authoritative_contract_version"
                    ),
                    expected_authoritative_status=self.captured.get(
                        "solve_authoritative_status"
                    ),
                )
                and netplan_disclosure_ready(
                    payload,
                    self.scope.records,
                    self.scope.tenant_id,
                    require_selected_candidate=True,
                )
            )
            authentic = authentic and all(proof.get(key) == previous.get(key) for key in ("solver_problem_hash", "selected_candidate_id", "policy_version_id", "requires_acknowledgement", "acknowledgement_id"))
            authentic = authentic and (
                row.get("solver_problem_hash") == proof.get("solver_problem_hash")
                and row.get("selected_candidate_id") == proof.get("selected_candidate_id")
                and row.get("disclosure_policy_version_id") == proof.get("policy_version_id")
                and (not proof.get("requires_acknowledgement") or (row.get("disclosure_acknowledgement_id") == proof.get("acknowledgement_id") == _as_dict(written[0] if written else {}).get("disclosure_acknowledgement_id")))
            )
        return self.result.check(
            fresh and same and authentic,
            "readback:written_record_identity", "new durable approval/report must match this write's id, actor, scope, content and correlation/authority", "durable-readback",
        )

    def readback(self, before: Mapping[str, Any]) -> bool:
        response, _ = self.send(self.spec.readback)
        payload = response.payload if not response.failed else {}
        self.after_payload = copy.deepcopy(payload)
        if self.spec.journey_id == "expansion":
            self.result.captured["disclosure_checked_at_after"] = dig(payload, "approval_disclosure_readiness.checked_at")
        after = self.identity(payload)
        self.result.after = after
        same = after is not None and after["record_id"] == before["record_id"]
        changed = same and after is not None and after["state"] != before["state"]
        markers = find_surrogate_values(payload)
        if self.spec.journey_id == "expansion":
            markers.extend(find_netplan_simulated_lease_markers(payload))
        if not response.failed and response.status == 200:
            if not self.bind_record(payload, stage="readback", step_name=self.spec.readback.name):
                return False
        if self.spec.journey_id == "intake" and not self.verify_intake_outcome(payload):
            return False
        if not self.verify_written_outcome(payload):
            return False
        if not self.result.check(
            not response.failed and response.status == 200 and changed and not markers,
            "readback:durable_state_change",
            (
                f"status={response.status} sameRecord={same} stateChanged={changed} "
                f"surrogatePaths={markers[:5] if markers else 'none'}"
            ),
            "durable-readback",
        ):
            return False
        if response.failed or response.status != 200:
            if not self.bind_record(payload, stage="readback", step_name=self.spec.readback.name):
                return False
        missing = self._missing(payload, self.spec.readback_required)
        mismatched = self._mismatches(payload, self.spec.readback_bindings)
        undisclosed = [
            path for path in self.spec.disclosure_keys if not exists(payload, self.path_of(path))
        ]
        self.result.check(
            not missing and not mismatched,
            "readback:outcome_receipt",
            (
                "complete"
                if not (missing or mismatched)
                else f"missing={missing} mismatched={mismatched}"
            ),
            "durable-readback",
        )
        if self.spec.disclosure_keys:
            self.result.check(
                not undisclosed,
                "disclosure:workspace_payload",
                "complete" if not undisclosed else f"missing={undisclosed}",
                "disclosure",
            )
        return not missing and not mismatched and not undisclosed

    def verify_intake_outcome(self, payload: Mapping[str, Any]) -> bool:
        action = str(_as_dict(self.scope.writes.get("decide")).get("action") or "")
        expected_reason = str(
            _as_dict(_as_dict(self.scope.writes.get("decide")).get("body")).get("reason") or ""
        ).strip()
        audit = self.spec.domain_audit
        row = self._domain_audit_row(audit) if audit is not None else None
        if row is None:
            return self.result.check(False, "audit:intake_decision", "fresh durable decision audit required", "audit")
        metadata = _as_dict(_as_dict(row).get("metadata"))
        reason = str(metadata.get("reason") or "").strip()
        if not reason or reason != expected_reason:
            return self.result.check(
                False,
                "audit:intake_decision",
                "fresh durable decision audit must match scoped reason",
                "audit",
            )
        post_payload = _as_dict(self.write_responses.get("decide"))
        before_audits = self.before_payload.get("auditEvents")
        post_audits = post_payload.get("auditEvents")
        if (
            not _object_rows(before_audits)
            or not _object_rows(post_audits)
            or len(post_audits) != len(before_audits) + 1
            or not _same_json(post_audits[:-1], before_audits)
            or not _same_json(post_audits[-1], row)
        ):
            return self.result.check(
                False,
                "audit:intake_decision",
                "POST /decide auditEvents must match durable GET decision audit row",
                "audit",
            )
        self.captured["intake_audit_id"] = row["id"]
        self.result.captured["intake_audit_id"] = row["id"]
        self.captured["intake_post_audit_id"] = post_audits[-1].get("id")
        self.result.captured["intake_post_audit_id"] = post_audits[-1].get("id")
        post_version = post_payload.get("version")
        post_stage = post_payload.get("stage")
        post_target_id = dig(post_payload, "matchResult.targetListingId")
        self.captured["intake_post_version"] = post_version
        self.result.captured["intake_post_version"] = post_version
        self.captured["intake_post_stage"] = post_stage
        self.result.captured["intake_post_stage"] = post_stage
        self.captured["intake_post_target_listing_id"] = post_target_id
        self.result.captured["intake_post_target_listing_id"] = post_target_id
        target_id = dig(payload, "matchResult.targetListingId")
        before_match = _as_dict(self.before_payload.get("matchResult"))
        after_match = _as_dict(payload.get("matchResult"))
        ok = (
            _same_json(post_version, payload.get("version"))
            and post_stage == payload.get("stage")
            and _same_json(post_payload.get("matchResult"), payload.get("matchResult"))
            and all(
                _same_json(post_payload.get(key), payload.get(key))
                for key in ("sourceId", "policy", "intakeMethod", "snapshotId")
            )
            and intake_decision_outcome_valid(
                action=action,
                before_state=_as_dict(_as_dict(self.result.before).get("state")),
                after_state=_as_dict(_as_dict(self.identity(payload)).get("state")),
                scoped_target_listing_id=self.scope.records.get("target_listing_id"),
            )
            and _intake_match_same(
                after_match,
                intake_match_after(action, before_match, target_id),
                INTAKE_MATCH_SIGNALS,
            )
        )
        if action in {"create", "revise", "duplicate"}:
            snapshot, _ = self.send(Step("durable_target_listing", "GET", f"{V1}/operator/network-listings"))
            rows = snapshot.payload.get("listings")
            rows_valid = _object_rows(rows)
            matches = (
                [row for row in rows if row.get("id") == target_id]
                if rows_valid
                else []
            )
            malformed_after_masks = sorted(
                {field for row in matches for field in _malformed_masks(row)}
            )
            # The whole served row, before it is reduced to the retained fields.
            listing_markers = find_surrogate_values(matches)
            facts = intake_effective_facts(self.before_payload["parsedFields"])
            matched_row = matches[0] if len(matches) == 1 and not malformed_after_masks else None
            before_listing, after_listing = (
                {key: copy.deepcopy(row.get(key)) for key in INTAKE_TARGET_FIELDS}
                if isinstance(row, dict)
                else None
                for row in (
                    self.before_listings.get(str(target_id)),
                    matched_row,
                )
            )
            source = intake_listing_source(
                action, self.before_payload, self.before_listings.get(str(target_id))
            )
            ok = (
                ok
                and not snapshot.failed
                and snapshot.status == 200
                and rows_valid
                and not malformed_after_masks
                and all(intake_listing_source_kept(row, source) for row in matches)
                and intake_target_listing_valid(
                    action=action,
                    before_listing=before_listing,
                    after_listing=after_listing,
                    target_listing_id=target_id,
                    tenant_id=self.scope.tenant_id,
                    source_id=self.before_payload.get("sourceId"),
                    snapshot_id=self.before_payload.get("snapshotId"),
                    intake_facts=facts,
                    audit_metadata=metadata,
                )
            )
            self.result.captured["intake_effective_facts"] = facts
            self.result.captured["intake_target_before"] = before_listing
            self.result.captured["intake_target_after"] = after_listing
            self.result.captured["intake_target_listing_id"] = target_id
            if not self.result.check(
                not listing_markers,
                "readback:target_listing_live",
                "none" if not listing_markers else f"surrogatePaths={listing_markers[:5]}",
                "data-binding",
            ):
                return False
        if not self.result.check(bool(ok), "readback:intake_decision_outcome",
                                 "fresh decision must bind the durable target/stage", "durable-readback"):
            return False
        changed = sorted(
            {
                name
                for served in (post_payload, payload)
                for name in intake_submission_changes(self.before_payload, served)
            }
        )
        return self.result.check(
            not changed,
            "readback:intake_submission_unchanged",
            "the submission read before the decision is the one its reply and readback serve"
            if not changed
            else f"changed={changed}",
            "durable-readback",
        )

    def _domain_audit_row(self, audit: DomainAuditSpec) -> dict[str, Any] | None:
        """The new row of the record's own durable audit trail for this write."""

        before_rows = dig(self.before_payload, self.path_of(audit.list_path))
        after_rows = dig(self.after_payload, self.path_of(audit.list_path))
        if not _object_rows(before_rows) or not _object_rows(after_rows):
            return None
        seen = {str(row.get(audit.id_field)) for row in before_rows}
        wanted = {key: self.path_of(template) for key, template in audit.match.items()}
        for row in after_rows:
            if (
                _present(row.get(audit.id_field))
                and str(row.get(audit.id_field)) not in seen
                and all(str(row.get(key)) == value for key, value in wanted.items())
            ):
                return row
        return None

    def _write_authorization(
        self, step: Step, events: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any] | None:
        """The allow decision of exactly this write, by this actor, in this tenant."""

        expected = expected_authorization(
            step, _as_dict(self.scope.writes.get(step.name)).get("action")
        )
        return next(
            (
                event
                for event in events
                if event.get("event_type") == SECURITY_EVENT_TYPE
                and _event_outcome(event) == "allow"
                and _present(event.get("event_id"))
                and event.get("actor") == self.scope.account_ids.get(step.actor)
                and _canonical_uuid(_as_dict(event.get("metadata")).get("tenant_id"))
                == self.scope.tenant_id
                and decision_authorizes(event.get("action"), event.get("resource"), expected)
            ),
            None,
        )

    def verify_audit(self) -> bool:
        ok = True
        domain = {audit.write: audit for audit in self._domain_audits()}
        scope_receipt = self.scope.as_receipt()
        for step in self.spec.writes:
            correlation_id = self.result.correlation_ids.get(step.name, "")
            response, events = self.audit_events(step.actor, correlation_id)
            authorization = self._write_authorization(step, events)
            is_gov_export = (
                self.spec.journey_id == "governance" and step.name == "export_evidence_package"
            )
            expected = expected_audit_binding(
                self.spec,
                step,
                scope_receipt,
                self._pending_export_captured if is_gov_export else self.result.captured,
                self.result.correlation_ids,
                write_readbacks=(
                    {step.name: self._pending_export_reply}
                    if is_gov_export
                    else self.result.write_readbacks
                ),
            )
            source = expected.source
            matched_ref: dict[str, Any] | None = None
            native_gap = ""
            if step.name in domain:
                row = self._domain_audit_row(domain[step.name])
                if row is not None and authorization is not None:
                    event_id = row.get(domain[step.name].id_field)
                    event_type = domain[step.name].event_type or str(row.get("action") or "")
                    if self.spec.journey_id == "governance":
                        actor_val = row.get("actor")
                        action_val = row.get("action")
                        entity_val = row.get("entityRef")
                        reason_val = str(row.get("reason") or "").strip()
                        corr_val = row.get("correlationId")
                    else:
                        meta = _as_dict(row.get("metadata"))
                        actor_val = row.get("actorName")
                        action_val = row.get("action")
                        entity_val = row.get("targetId")
                        reason_val = str(meta.get("reason") or "").strip()
                        corr_val = row.get("correlationId")
                    candidate = {
                        "write": step.name,
                        "correlation_id": corr_val,
                        "event_id": event_id,
                        "event_type": event_type,
                        "source": "durable-readback",
                        "actor": actor_val,
                        "action": action_val,
                        "entity": entity_val,
                        "reason": reason_val,
                        "authorization_event_id": authorization["event_id"],
                        "authorization_action": authorization["action"],
                        "authorization_resource": authorization["resource"],
                    }
                    if audit_ref_matches_binding(candidate, expected):
                        matched_ref = candidate
            else:
                for event in events:
                    if event.get("event_type") == SECURITY_EVENT_TYPE:
                        continue
                    meta = _as_dict(event.get("metadata"))
                    if _canonical_uuid(meta.get("tenant_id")) != self.scope.tenant_id:
                        continue
                    if (
                        self.spec.journey_id == "franchise"
                        and step.name == "report"
                        and meta.get("storeId") != self.scope.records.get("store_id")
                    ):
                        continue
                    if (
                        self.spec.journey_id == "expansion"
                        and step.name == "solve"
                        and (
                            meta.get("scenarioId") != self.scope.records.get("scenario_id")
                            or (
                                meta.get("solverStatus") is not None
                                and _normalized_netplan_solver_status(meta.get("solverStatus"))
                                != self.captured.get("solve_solver_status")
                            )
                            or (
                                meta.get("solverVersion") is not None
                                and meta.get("solverVersion") != self.captured.get("solve_solver_version")
                            )
                        )
                    ):
                        continue
                    if (
                        self.spec.journey_id == "operations"
                        and step.name == "transition"
                        and (
                            meta.get("issueId") != self.scope.records.get("issue_id")
                            or _canonical_uuid(meta.get("actor_subject_id"))
                            != self.scope.account_ids.get("primary")
                            or meta.get("actionType") != _as_dict(self.scope.writes.get("transition")).get("action")
                            or meta.get("workflowAuditId") != self.captured.get("workflow_audit_id")
                            or meta.get("reviewRecordHash") != self.captured.get("transition_review_record_hash")
                        )
                    ):
                        continue
                    if (
                        self.spec.journey_id == "growth"
                        and step.name == "price_action"
                        and meta.get("plan_id") != self.scope.records.get("plan_id")
                    ):
                        continue
                    if (
                        self.spec.journey_id == "expansion"
                        and step.name in {"submit", "decide"}
                        and meta.get("scenario_id") != self.scope.records.get("scenario_id")
                    ):
                        continue
                    if authorization is None:
                        continue
                    resource_val = event.get("resource")
                    if (
                        self.spec.journey_id == "growth"
                        and step.name == "adlift_job"
                        and resource_val == "adlift/incrementality-job"
                        and _present(event.get("job_id"))
                    ):
                        entity_val = f"adlift/incrementality-job/{event['job_id']}"
                    else:
                        entity_val = resource_val
                    reason_val = ""
                    for key in ("reason", "note", "comment", "message"):
                        raw_reason = meta.get(key)
                        if isinstance(raw_reason, str) and raw_reason.strip():
                            reason_val = raw_reason.strip()
                            break
                    if not reason_val:
                        raw_reason = event.get("reason")
                        if isinstance(raw_reason, str) and raw_reason.strip():
                            reason_val = raw_reason.strip()
                    if (
                        not reason_val
                        and self.spec.journey_id == "operations"
                        and step.name == "transition"
                    ):
                        op_write = _as_dict(self.scope.writes.get("transition"))
                        op_action = str(op_write.get("action") or "")
                        history_key = "outcomeReviews" if op_action == "outcome" else "workflowRecords"
                        after_issue = _as_dict(self.after_payload.get("issue"))
                        after_rows = after_issue.get(history_key)
                        if isinstance(after_rows, list) and after_rows and isinstance(after_rows[-1], dict):
                            rec = after_rows[-1]
                            if (
                                meta.get("reviewRecordHash") == _store_ops_review_record_hash(rec)
                                and rec.get("auditEventId") == event.get("event_id")
                                and isinstance(rec.get("submission"), dict)
                            ):
                                reason_val = (
                                    _operations_transition_reason(
                                        op_action, rec["submission"], allow_envelope=False
                                    )
                                    or ""
                                )
                    candidate = {
                        "write": step.name,
                        "correlation_id": event.get("correlation_id"),
                        "event_id": event.get("event_id"),
                        "event_type": event.get("event_type"),
                        "source": "platform",
                        "outcome": _event_outcome(event),
                        "actor": event.get("actor"),
                        "action": event.get("action"),
                        "entity": entity_val,
                        "reason": reason_val,
                        "authorization_event_id": authorization["event_id"],
                        "authorization_action": authorization["action"],
                        "authorization_resource": authorization["resource"],
                    }
                    if self.spec.journey_id == "franchise" and step.name == "report":
                        candidate["reason_digest"] = _franchise_report_reason_digest(
                            meta,
                            self.after_payload.get("reports"),
                            report_id=self.captured.get("report_id"),
                            store_id=self.scope.records.get("store_id"),
                            subject_id=self.scope.account_ids.get("primary"),
                            correlation_id=correlation_id,
                            outcomes=_as_dict(scope_receipt.get("authorized_outcomes")),
                        )
                    if self.spec.journey_id == "expansion" and step.name in {"solve", "submit", "decide"}:
                        candidate["scenario_id"] = (
                            meta.get("scenarioId") if step.name == "solve" else meta.get("scenario_id")
                        )
                    if self.spec.journey_id == "growth" and step.name == "price_action":
                        candidate["plan_id"] = meta.get("plan_id")
                        if expected.require_decision_id:
                            candidate["decision_id"] = meta.get("decision_id")
                    if is_gov_export:
                        candidate.update(
                            {
                                name: copy.deepcopy(meta[name])
                                for name in GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT
                                if name in meta
                            }
                        )
                    if self.spec.journey_id == "operations" and step.name == "transition":
                        candidate["actor_subject_id"] = _canonical_uuid(meta.get("actor_subject_id"))
                        candidate["issue_id"] = meta.get("issueId")
                        candidate["workflow_audit_id"] = meta.get("workflowAuditId")
                        candidate["review_record_hash"] = meta.get("reviewRecordHash")
                    if audit_ref_matches_binding(candidate, expected):
                        matched_ref = candidate
                        native_gap = ""
                        break
                    # A digest-only event is judged on its digest; its text is never a gap.
                    reason_key = "reason_digest" if expected.reason_as_digest_only else "reason"
                    gaps = [
                        key for key in ("actor", "action", "entity", reason_key) if not candidate[key]
                    ]
                    if candidate["actor"] == "system":
                        gaps.insert(0, "authenticated actor")
                    if expected.require_decision_id and not candidate.get("decision_id"):
                        gaps.append("decision_id")
                    if gaps:
                        # An export event that failed its binding confirms none of its values.
                        served_type = (
                            "exportEvent" if is_gov_export else candidate["event_type"]
                        )
                        native_gap = (
                            f" upstreamGap={served_type} carries no {', '.join(gaps)}"
                            f" (owner {PLATFORM_AUDIT_OWNERS.get(step.name, 'unknown')})"
                        )
            if matched_ref is not None:
                if is_gov_export:
                    self._pending_export_audit_ref = matched_ref
                else:
                    self.result.audit_refs.append(matched_ref)
            ok = (
                self.result.check(
                    matched_ref is not None and authorization is not None,
                    f"audit:{step.name}",
                    (
                        f"status={response.status} source={source} "
                        f"businessEvent={'found' if matched_ref is not None else 'missing'} "
                        f"authorizationEvent={'found' if authorization else 'missing'}"
                        f"{native_gap}"
                    ),
                    "audit",
                )
                and ok
            )
        if self.spec.policy is not None:
            policy_outcome = _as_dict(self.result.policy_outcome)
            submitted = _as_dict(policy_outcome.get("submission"))
            if submitted:
                policy_step = self.spec.policy.submit
                request_corr = str(policy_outcome.get("correlation_id") or "")
                native_corr = str(submitted.get("correlation_id") or "")
                auth_response, auth_events = self.audit_events(policy_step.actor, request_corr)
                authorization = self._write_authorization(policy_step, auth_events)
                if native_corr == request_corr:
                    biz_response, biz_events = auth_response, auth_events
                else:
                    biz_response, biz_events = self.audit_events(policy_step.actor, native_corr)
                expected = expected_audit_binding(
                    self.spec,
                    policy_step,
                    scope_receipt,
                    self.result.captured,
                    self.result.correlation_ids,
                    policy_outcome=policy_outcome,
                )
                matched_ref = None
                if authorization is not None:
                    for event in biz_events:
                        if event.get("event_type") == SECURITY_EVENT_TYPE:
                            continue
                        meta = _as_dict(event.get("metadata"))
                        if _canonical_uuid(meta.get("tenant_id")) != self.scope.tenant_id:
                            continue
                        if meta.get("intake_id") != submitted.get("intake_id"):
                            continue
                        reason_val = ""
                        for key in ("reason", "note", "comment", "message"):
                            raw_reason = meta.get(key)
                            if isinstance(raw_reason, str) and raw_reason.strip():
                                reason_val = raw_reason.strip()
                                break
                        if not reason_val:
                            raw_reason = event.get("reason")
                            if isinstance(raw_reason, str) and raw_reason.strip():
                                reason_val = raw_reason.strip()
                        candidate = {
                            "write": policy_step.name,
                            "correlation_id": event.get("correlation_id"),
                            "event_id": event.get("event_id"),
                            "event_type": event.get("event_type"),
                            "source": "platform",
                            "outcome": _event_outcome(event),
                            "actor": event.get("actor"),
                            "action": event.get("action"),
                            "entity": event.get("resource"),
                            "reason_digest": (
                                outcome_content_digest({"reason": reason_val}) if reason_val else ""
                            ),
                            "authorization_event_id": authorization["event_id"],
                            "authorization_action": authorization["action"],
                            "authorization_resource": authorization["resource"],
                            "authorization_correlation_id": request_corr,
                        }
                        if audit_ref_matches_binding(candidate, expected):
                            matched_ref = candidate
                            break
                if matched_ref is not None:
                    self.result.audit_refs.append(matched_ref)
                ok = (
                    self.result.check(
                        matched_ref is not None and authorization is not None,
                        f"audit:{policy_step.name}",
                        (
                            f"authStatus={auth_response.status} bizStatus={biz_response.status} "
                            f"source={expected.source} "
                            f"businessEvent={'found' if matched_ref is not None else 'missing'} "
                            f"authorizationEvent={'found' if authorization else 'missing'}"
                        ),
                        "audit",
                    )
                    and ok
                )
        distinct = self.result.check(
            self.evidence_is_distinct(),
            "audit:distinct_requests",
            "each read and write needs its own correlation, authorization event and "
            "business event, none of them used by another request or journey",
            "audit",
        )
        if distinct:
            self.commit_governance_export()
        return distinct and ok

    def _domain_audits(self) -> tuple[DomainAuditSpec, ...]:
        return (self.spec.domain_audit,) if self.spec.domain_audit is not None else ()

    def verify_policy(self) -> bool:
        policy = self.spec.policy
        if policy is None:
            return True
        response, correlation_id = self.send(policy.submit, label="policy")
        self.result.correlation_ids[policy.submit.name] = correlation_id
        # The original native admission owner creates a SUBMITTED graph. It
        # does not synchronously evaluate source policy or return legacy READY.
        submitted = response.payload
        response_headers = getattr(response, "headers", None)
        idempotency_replayed = _idempotency_replayed_header(response_headers)
        replayed = replayed_write_markers(
            submitted if not response.failed else {},
            headers=response_headers,
            require_replay_header=True,
        )
        outcome: dict[str, Any] = {
            "status": response.status,
            "correlation_id": correlation_id,
            "idempotency_replayed": idempotency_replayed,
            "mode": "quarantined",
            "durable": False,
        }
        if replayed:
            outcome["replayed"] = replayed
        receipt_keys = ("intake_id", "transition_id", "audit_event_id", "outbox_event_id", "correlation_id")
        admitted = (
            not response.failed and response.status in policy.submit.expect
            and idempotency_replayed is False
            and not replayed
            and submitted.get("processing_state") == "SUBMITTED"
            and submitted.get("intake_method") == "URL"
            and type(submitted.get("version")) is int and submitted["version"] == 1
            and _present(submitted.get("submitted_at"))
            and all(_canonical_uuid(submitted.get(key)) for key in receipt_keys)
        )
        proven = False
        if admitted:
            outcome["submission"] = {key: submitted.get(key) for key in (
                *receipt_keys, "processing_state", "intake_method", "version", "submitted_at")}
            self.captured["policy_intake_id"] = submitted["intake_id"]
            deadline = self.monotonic() + self.job_deadline_seconds
            # One submitted command; bounded GETs only, no retry/new key,
            # scheduler kick, manual completion or synthetic worker result.
            while True:
                readback, _ = self.send(Step("policy_readback", "GET", policy.readback_path), label="policy-readback")
                if (readback.failed or readback.status != 200
                        or not isinstance(readback.payload.get("processing_state"), str)
                        or readback.payload["processing_state"] not in {
                            "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY"}
                        or self.monotonic() >= deadline):
                    break
                self.sleep(self.poll_interval_seconds)
            row = readback.payload
            source = _as_dict(row.get("source_info"))
            history = _as_dict(row.get("processing_history"))
            evidence = _as_dict(row.get("processing_evidence"))
            transitions = history.get("items")
            url_fields = source.get("url_fields")
            original = next((field for field in url_fields
                             if isinstance(field, dict) and field.get("field_path") == "originalUrl"), {}) if isinstance(url_fields, list) else {}
            authorized = _as_dict(self.scope.as_receipt()["authorized_outcomes"]["policy_probe"])
            outcome.update({
                "readback_status": readback.status,
                "record_id": row.get("intake_id"), "tenant_id": row.get("tenant_id"),
                "submitter_subject_id": row.get("submitter_subject_id"),
                "scope": row.get("scope"), "version": row.get("version"),
                "processing_state": row.get("processing_state"), "intake_method": row.get("intake_method"),
                "submitted_at": row.get("submitted_at"), "native_correlation_id": row.get("correlation_id"),
                "source_id": source.get("source_id"), "policy": source.get("recorded_policy_state"),
                "original_url_digest": outcome_content_digest({"original_url": original.get("effective")}),
                "resolution_absent": "resolution" in row and row["resolution"] is None,
                "history": {key: history.get(key) for key in (
                    "intake_id", "intake_version", "through_sequence", "next_cursor", "previous_cursor")},
                "transitions": [{key: item.get(key) for key in (
                    "transition_id", "sequence_no", "from_state", "to_state",
                    "actor_subject_id", "service_principal", "permission", "reason_code",
                    "expected_version", "resulting_version", "job_id", "source_policy_version",
                    "source_snapshot_id", "match_case_id", "correlation_id", "causation_id")}
                    for item in transitions if isinstance(item, dict)] if isinstance(transitions, list) else None,
                "evidence": {key: evidence.get(key) for key in (
                    "intake_id", "intake_version", "through_at", "observed_at", "next_cursor", "previous_cursor")},
                "evidence_count": len(evidence["items"]) if isinstance(evidence.get("items"), list) else None,
            })
            trail = outcome["transitions"] or []
            proven = (
                not readback.failed and readback.status == 200
                and row.get("intake_id") == submitted["intake_id"]
                and row.get("tenant_id") == self.scope.tenant_id
                and row.get("submitter_subject_id") == self.scope.account_ids["primary"]
                and row.get("scope") == authorized.get("scope") and row.get("intake_method") == "URL"
                and row.get("submitted_at") == submitted["submitted_at"]
                and row.get("correlation_id") == submitted["correlation_id"]
                and row.get("processing_state") == policy.quarantine_stage
                and isinstance(source.get("recorded_policy_state"), str)
                and source["recorded_policy_state"] in policy.blocked_policies
                and source.get("source_id") == authorized.get("source_id")
                and original.get("masked") is False
                and outcome["original_url_digest"] == authorized.get("original_url_digest")
                and outcome["resolution_absent"] and outcome["evidence_count"] == 0
                and type(row.get("version")) is int and row["version"] > submitted["version"]
                and all(page.get("intake_id") == submitted["intake_id"]
                        and page.get("intake_version") == row["version"]
                        and "next_cursor" in page and page["next_cursor"] is None
                        and "previous_cursor" in page and page["previous_cursor"] is None
                        for page in (history, evidence))
                and _present(evidence.get("observed_at")) and evidence.get("through_at") == evidence.get("observed_at")
                and history.get("through_sequence") == len(trail) == row["version"]
                and native_policy_trail_valid(
                    transitions,
                    submission=submitted,
                    submitter_id=self.scope.account_ids["primary"],
                    recorded_policy_state=source.get("recorded_policy_state"),
                )
            )
            outcome["durable"] = bool(proven)
        self.result.policy_outcome = outcome
        self.result.negative_probes["policy_rejected"] = proven
        return self.result.check(
            proven,
            "policy:blocked_source_rejected",
            json.dumps(outcome, sort_keys=True, default=str),
            "policy",
        )

    def run(self) -> None:
        try:
            self._run()
        except PreflightViolation as exc:  # pragma: no cover - programming error guard
            self.result.check(False, "preflight:violation", str(exc), "release")
        except KeyError as exc:
            self.result.check(
                False,
                "scope:variable",
                f"journey variable {exc} is not authorized in scope",
                "scope-authorization",
            )
        except (ArithmeticError, AttributeError, TypeError, ValueError) as exc:
            # A served value no check can evaluate fails this journey at this
            # point; the other journeys and the report must still complete.
            self.result.check(
                False,
                "payload:unprocessable",
                f"served evidence could not be evaluated: {type(exc).__name__}",
                "durable-readback",
            )
        finally:
            self.http.writes_armed = False
            self.result.settle()

    def _run(self) -> None:
        self._ensure_actor_summary()
        for actor in self.spec.actors:
            if not self.sign_in(actor):
                return
        # Authenticate through the real BFF, then bind BOTH its upstream and
        # the Web revision before even reading the authorized business record.
        response, _ = self.send(Step("bff_release_identity", "GET", RELEASE_IDENTITY_PATH))
        self.result.release_identity = served_release_identity(response.payload, include_web=True)
        errors = release_identity_failures(
            self.result.release_identity, self.binding, include_web=True
        )
        if not self.result.check(
            not response.failed and response.status == 200 and not errors,
            "runtime:bff_release_binding", "; ".join(detail for _, _, detail in errors)
            or f"status={response.status}", "release",
        ):
            return
        if (
            self.evidence_class == EVIDENCE_SIMULATED
            and not self.verify_business_invitation_provenance(
                self.read_identity_provenance(),
                self.read_identity_provenance(foreign=True)
                if not FOREIGN_ACTOR_SLOTS.isdisjoint(self.spec.actors)
                else None,
            )
        ):
            return
        payload = self.read_record()
        if payload is None:
            return
        before = self.identity(payload)
        if not self.result.check(
            before is not None,
            "read:record_identity",
            f"{self.spec.record_id_path}={'present' if before else '<missing>'}",
            "business-data",
        ):
            return
        assert before is not None
        self.result.before = before
        self.before_payload = copy.deepcopy(payload)
        if not self.prove_grants() or not self.ui_ready():
            return
        # Every preflight fact is proven: only now may a mutation leave.
        self.result.preflight_passed = True
        self.http.writes_armed = True
        if not self.probe_cross_tenant() or not self.probe_denied_role(before):
            return
        if self.spec.journey_id == "governance" and (
            not self.probe_decision_role_export_denied(before)
            or not self.probe_cross_tenant_export_denied()
        ):
            return
        if not self.perform_writes() or not self.await_job():
            return
        if not self.readback(before) or not self.approver_readback() or not self.exporter_readback():
            return
        self.verify_policy()
        self.verify_audit()


# ---------------------------------------------------------------------------
# Runtime preflight (anonymous API reads only)
# ---------------------------------------------------------------------------


API_IDENTITY_FIELDS = ("release_sha", "release_profile", "release_profile_valid", "manifest_digest")
WEB_IDENTITY_FIELDS = ("web_release_sha", "web_release_profile", "web_manifest_digest")


def served_release_identity(
    payload: Mapping[str, Any], *, include_web: bool = False
) -> dict[str, Any]:
    """The release fields actually served, kept as receipt evidence."""

    fields = API_IDENTITY_FIELDS + (WEB_IDENTITY_FIELDS if include_web else ())
    return {key: copy.deepcopy(payload[key]) for key in fields if key in payload}


def release_identity_failures(
    payload: Mapping[str, Any], binding: ReleaseBinding, *, include_web: bool = False
) -> list[tuple[str, str, str]]:
    """Compare side-effect-free, server-owned identity with the admitted artifact."""
    wanted: dict[str, Any] = {
        "release_sha": binding.release_sha,
        "release_profile": binding.profile,
        "release_profile_valid": True,
        "manifest_digest": binding.manifest_digest,
    }
    if include_web:
        wanted.update({
            "web_release_sha": binding.release_sha,
            "web_release_profile": binding.profile,
            "web_manifest_digest": binding.manifest_digest,
        })
    return [
        (f"runtime:{key}", "release", f"{key} is missing or differs from admitted release")
        for key, expected in wanted.items() if not _same_json(payload.get(key), expected)
    ]


def runtime_preflight(
    api: HttpClient | None, binding: ReleaseBinding
) -> tuple[list[tuple[str, str, str]], dict[str, Any] | None]:
    """Return the failures and the identity the API served (``None`` if none).

    No readiness calls: that endpoint may trigger real provider probes.
    """
    if api is None:
        return [
            ("runtime:api_origin", "release", f"no usable deployed API origin ({API_URL_ENV})")
        ], None
    response = api.request("GET", RELEASE_IDENTITY_PATH, authenticated=False)
    if response.failed or response.status != 200:
        return [
            ("runtime:release_identity", "release", "read-only runtime identity unavailable")
        ], None
    served = served_release_identity(response.payload)
    return release_identity_failures(served, binding), served


# ---------------------------------------------------------------------------
# Orchestration and receipt
# ---------------------------------------------------------------------------


def select_journeys(selection: Sequence[str] | None) -> tuple[list[JourneySpec], list[str]]:
    if not selection:
        return list(JOURNEYS), []
    unknown = [value for value in selection if value not in JOURNEYS_BY_ID]
    wanted = set(selection)
    return [spec for spec in JOURNEYS if spec.journey_id in wanted], unknown


def receipt_digest(receipt: Mapping[str, Any]) -> str:
    payload = {key: value for key, value in receipt.items() if key != "receipt_digest"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def runner_identity() -> dict[str, str]:
    """Identify the actual runner bytes, not an asserted deployment version."""
    return {
        "path": RUNNER_PATH,
        "source_digest": "sha256:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def command_evidence_class(command: Sequence[str]) -> str | None:
    """Read the exact class option for producer/verifier consistency.

    Absence means the CLI's LIVE default. Duplicate (including conflicting),
    missing-value or unknown class options are not an unambiguous invocation.
    This only binds command metadata; it grants no execution admission.
    """
    if (not isinstance(command, (list, tuple)) or not command
            or not all(isinstance(part, str) for part in command)):
        return None
    values: list[str] = []
    for index, part in enumerate(command[1:], 1):
        if part == "--evidence-class":
            if index + 1 >= len(command):
                return None
            values.append(command[index + 1])
        elif part.startswith("--evidence-class="):
            values.append(part.partition("=")[2])
    if not values:
        return EVIDENCE_LIVE
    return values[0] if len(values) == 1 and values[0] in EVIDENCE_CLASSES else None


def _command_option_values(command: Sequence[str], option: str) -> list[str] | None:
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(part, str) for part in command)
    ):
        return None
    values: list[str] = []
    index = 1
    while index < len(command):
        part = command[index]
        if part == "--":
            break
        if part == option:
            if index + 1 >= len(command):
                return None
            values.append(command[index + 1])
            index += 2
        elif part.startswith(f"{option}="):
            values.append(part.partition("=")[2])
            index += 1
        else:
            index += 1
    return values


def command_expected_sha(command: Sequence[str]) -> tuple[bool, str | None]:
    """Read an explicit ``--expected-sha`` CLI option, if present."""
    values = _command_option_values(command, "--expected-sha")
    if values is None:
        return False, None
    if not values:
        return True, None
    if len(values) != 1:
        return False, None
    normalized = values[0].strip().lower()
    if not SHA_PATTERN.fullmatch(normalized):
        return False, None
    return True, normalized


def command_expected_manifest_digest(command: Sequence[str]) -> tuple[bool, str | None]:
    """Read an explicit ``--expected-manifest-digest`` CLI option, if present."""
    values = _command_option_values(command, "--expected-manifest-digest")
    if values is None:
        return False, None
    if not values:
        return True, None
    if len(values) != 1:
        return False, None
    normalized = values[0].strip().lower()
    if not DIGEST_PATTERN.fullmatch(normalized):
        return False, None
    return True, normalized


def command_selected_journeys(command: Sequence[str]) -> list[str] | None:
    """Read the exact ``--journey`` selection from command argv, or ``None`` if invalid."""
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(part, str) for part in command)
    ):
        return None
    selected: list[str] = []
    index = 1
    while index < len(command):
        part = command[index]
        if part == "--journey":
            if index + 1 >= len(command) or command[index + 1] not in JOURNEYS_BY_ID:
                return None
            selected.append(command[index + 1])
            index += 2
        elif part.startswith("--journey="):
            value = part.partition("=")[2]
            if value not in JOURNEYS_BY_ID:
                return None
            selected.append(value)
            index += 1
        else:
            index += 1
    if not selected:
        return list(JOURNEY_IDS)
    wanted = set(selected)
    return [spec.journey_id for spec in JOURNEYS if spec.journey_id in wanted]


def run_journeys(
    *,
    binding: ReleaseBinding,
    scope_document: Mapping[str, Any] | None,
    selection: Sequence[str] | None,
    web: HttpClient | None,
    web_origin: str,
    api: HttpClient | None,
    environ: Mapping[str, str],
    command: Sequence[str],
    now: str,
    evidence_class: str = EVIDENCE_LIVE,
    run_id: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    job_deadline_seconds: float = 600.0,
    poll_interval_seconds: float = 10.0,
    ui_driver: UiDriver | None = None,
) -> dict[str, Any]:
    """Run the selected journeys and return the sealed receipt."""

    run_id = run_id or f"journey-{binding.release_sha[:12] or 'unbound'}-{uuid4().hex[:8]}"
    specs, unknown = select_journeys(selection)
    simulated = evidence_class == EVIDENCE_SIMULATED
    identity_reader = identity_reader_from_env(environ) if simulated else None
    foreign_identity_reader = (
        identity_reader_from_env(environ, foreign=True) if simulated else None
    )
    redact = _redactor(
        *(
            reader.password
            for reader in (identity_reader, foreign_identity_reader)
            if reader is not None
        ),
        *(
            credential_from_env(spec, slot, environ).password
            for spec in JOURNEYS
            for slot in ACTOR_SLOTS
        )
    )

    shared: list[tuple[str, str, str]] = []
    valid_evidence_class = type(evidence_class) is str and evidence_class in EVIDENCE_CLASSES
    if not valid_evidence_class:
        shared.append(("evidence:class", "scope-authorization", "unknown evidence class"))
    if command_evidence_class(command) != evidence_class:
        shared.append((
            "evidence:command_class", "scope-authorization",
            "command evidence class is ambiguous or differs from requested evidence class",
        ))
    cmd_sha_ok, cmd_sha = command_expected_sha(command)
    cmd_sha_matches = cmd_sha_ok and (cmd_sha is None or cmd_sha == binding.release_sha)
    if not cmd_sha_matches:
        shared.append((
            "release:command_sha",
            "release",
            "command --expected-sha is ambiguous, invalid, or differs from bound release SHA",
        ))
    cmd_digest_ok, cmd_digest = command_expected_manifest_digest(command)
    cmd_digest_matches = cmd_digest_ok and (
        cmd_digest is None or cmd_digest == binding.manifest_digest
    )
    if not cmd_digest_matches:
        shared.append((
            "release:command_manifest_digest",
            "release",
            "command --expected-manifest-digest is ambiguous, invalid, or differs from bound manifest digest",
        ))
    if unknown:
        shared.append(("selection", "scope-authorization", f"unknown journeys={unknown}"))
    elif command_selected_journeys(command) != [spec.journey_id for spec in specs]:
        shared.append(
            (
                "selection:command",
                "scope-authorization",
                "command --journey selection is ambiguous or differs from requested selection",
            )
        )
    for error in binding.errors:
        shared.append(("release:manifest_binding", "release", error))
    admitted = binding.execution_admitted(evidence_class)
    api_identity: dict[str, Any] | None = None
    scope_journeys: dict[str, Any] = {}
    scope_header: dict[str, Any] = {}
    if admitted or binding.full_admitted:
        scope_journeys, scope_header, scope_errors = parse_scope(
            scope_document, binding=binding, evidence_class=evidence_class
        )
        shared.extend(("scope:authorization", "scope-authorization", e) for e in scope_errors)
        if not admitted:
            # A full release may serve any environment, so it proves no isolation.
            shared.append((
                "preflight:simulated_isolation", "release",
                f"sealed release profile {binding.profile!r} is not confined to Dev; SIMULATED "
                f"may only execute on a {RELEASE_PROFILE_DEV_ADMIN!r} release",
            ))
        if not shared:
            runtime_failures, api_identity = runtime_preflight(api, binding)
            shared.extend(runtime_failures)
        if web is None:
            shared.append(("web:origin", "web", f"no usable deployed Web origin ({WEB_URL_ENV})"))

    results: list[JourneyResult] = []
    earlier_identities: set[tuple[str, str]] = set()
    seen_invitation_bindings: dict[tuple[str, str], str] = {}
    for spec in specs:
        result = JourneyResult(journey_id=spec.journey_id, selector=spec.selector)
        results.append(result)
        if binding.valid and not admitted and not binding.full_admitted:
            result.check(
                False,
                "preflight:release_profile_admission",
                (
                    f"sealed release profile {binding.profile!r} carries no full business "
                    "acceptance admission"
                    + (
                        f"; caller {RELEASE_PROFILE_ENV}={binding.caller_profile!r} refused"
                        if binding.caller_override_refused
                        else ""
                    )
                ),
                "release-profile",
            )
            result.status = STATUS_NOT_ADMITTED
            continue
        for name, dependency, detail in shared:
            result.check(False, name, detail, dependency)
        if result.blockers:
            result.settle()
            continue
        raw_entry = scope_journeys.get(spec.journey_id)
        raw_actors = (
            {
                str(k): str(v).strip()
                for k, v in _as_dict(raw_entry.get("actors")).items()
                if isinstance(v, str) and v.strip()
            }
            if isinstance(raw_entry, Mapping)
            else {}
        )
        scope, scope_blockers = journey_scope(spec, raw_entry)
        for dependency, detail in scope_blockers:
            result.check(False, f"preflight:{dependency}", detail, dependency)
        credentials = {slot: credential_from_env(spec, slot, environ) for slot in spec.actors}
        for slot, credential in credentials.items():
            if not credential.configured:
                prefix = spec.env_prefix(slot)
                dependency = "named-approval" if slot == "approver" else "business-credential"
                result.check(
                    False,
                    f"preflight:{slot}_credential",
                    f"missing {prefix}_USERNAME/{prefix}_PASSWORD",
                    dependency,
                )
            elif (
                (scope is not None and credential.username != scope.actors.get(slot))
                or (scope is None and slot in raw_actors and credential.username != raw_actors.get(slot))
            ):
                result.check(
                    False,
                    f"preflight:{slot}_credential",
                    f"{slot} credential is not the account the scope authorizes",
                    "scope-authorization",
                )
        if scope is not None:
            result.scope = scope.as_receipt()
            if simulated:
                result.check(
                    scope.tenant_id == SIMULATED_TENANT_ID,
                    "preflight:simulated_tenant",
                    f"tenant_id={scope.tenant_id} (SIMULATED may only use {SIMULATED_TENANT_ID})",
                    "scope-authorization",
                )
        if result.blockers or scope is None or web is None:
            result.settle()
            continue
        runner = JourneyRunner(
            spec,
            web=web,
            web_origin=web_origin,
            scope=scope,
            binding=binding,
            credentials=credentials,
            run_id=run_id,
            result=result,
            monotonic=monotonic,
            sleep=sleep,
            job_deadline_seconds=job_deadline_seconds,
            poll_interval_seconds=poll_interval_seconds,
            ui_driver=ui_driver,
            earlier_identities=earlier_identities,
            evidence_class=evidence_class,
            identity_reader=identity_reader,
            foreign_identity_reader=foreign_identity_reader,
            seen_invitation_bindings=seen_invitation_bindings,
        )
        runner.run()
        # An export refused at the end is not saved, but its ids still cannot prove a later write.
        earlier_identities |= used_identities(runner.evidence_identities())

    statuses = {result.journey_id: result.status for result in results}
    complete = [result.journey_id for result in results] == list(JOURNEY_IDS)
    all_passed = (
        bool(results) and not unknown and all(s == STATUS_PASSED for s in statuses.values())
    )
    if all_passed:
        overall = STATUS_PASSED
    elif results and all(s == STATUS_NOT_ADMITTED for s in statuses.values()):
        overall = STATUS_NOT_ADMITTED
    elif any(s == STATUS_FAILED for s in statuses.values()):
        overall = STATUS_FAILED
    else:
        overall = STATUS_BLOCKED
    receipt: dict[str, Any] = {
        "kind": RECEIPT_KIND,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "generated_at": now,
        "evidence_class": evidence_class if valid_evidence_class else None,
        "runner": runner_identity(),
        "run_id": run_id,
        "source_sha": binding.release_sha,
        "release": {**binding.as_dict(), "api_identity": api_identity},
        "scope_authorization": scope_header,
        "selection": [spec.journey_id for spec in specs],
        "complete_selection": complete,
        "command": {
            "argv": [redact(part) for part in command],
            "exit_code": 0 if all_passed else 1,
        },
        "journeys": {result.journey_id: result.as_dict(redact) for result in results},
        "summary": {
            "status": overall,
            "statuses": statuses,
            "full_acceptance_eligible": (
                all_passed and complete and binding.full_admitted
                and evidence_class == EVIDENCE_LIVE
            ),
        },
        "offline_fixture": False,
        "secret_values_redacted": True,
    }
    receipt["receipt_digest"] = receipt_digest(receipt)
    return receipt


# ---------------------------------------------------------------------------
# Receipt verification (used by check_live_e2e_gate.py)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReceiptCheck:
    ok: bool
    name: str
    detail: str
    dependency: str = "business-journey"


def _forbidden_keys(value: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if str(key).lower() in FORBIDDEN_RECEIPT_KEYS:
                found.append(here)
            found.extend(_forbidden_keys(item, here))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_forbidden_keys(item, f"{path}[{index}]"))
    return found


@dataclass(frozen=True)
class ExpectedAuditBinding:
    source: str
    actor: str | None
    action: str
    entity: str | None
    correlation_id: str | None
    event_type_exact: str | None = None
    event_type_prefix: str = ""
    reason_exact: str | None = None
    reason_digest: str | None = None
    event_id_exact: str | None = None
    require_event_id_exact: bool = False
    allowed_outcomes: frozenset[str] = frozenset()
    require_reason_exact: bool = False
    require_reason_digest: bool = False
    reason_as_digest_only: bool = False
    authorization_correlation_id: str | None = None
    scenario_id: str | None = None
    require_scenario_id: bool = False
    actor_subject_id: str | None = None
    require_actor_subject_id: bool = False
    issue_id: str | None = None
    require_issue_id: bool = False
    plan_id: str | None = None
    require_plan_id: bool = False
    decision_id: str | None = None
    require_decision_id: bool = False
    #: Binding values for GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT; ``None`` for other writes.
    export_metadata_bindings: Mapping[str, Any] | None = None
    workflow_audit_id: str | None = None
    review_record_hash: str | None = None
    require_workflow_record: bool = False


def expected_audit_binding(
    spec: JourneySpec,
    step: Step,
    scope_receipt: Mapping[str, Any],
    captured: Mapping[str, Any],
    correlation_ids: Mapping[str, Any],
    *,
    policy_outcome: Mapping[str, Any] | None = None,
    write_readbacks: Mapping[str, Any] | None = None,
) -> ExpectedAuditBinding:
    """Return the authoritative actor/action/entity/reason/correlation contract for one write."""

    accounts = _as_dict(scope_receipt.get("account_ids"))
    records = _as_dict(scope_receipt.get("records"))
    actions = _as_dict(scope_receipt.get("authorized_actions"))
    outcomes = _as_dict(scope_receipt.get("authorized_outcomes"))
    actor = _canonical_uuid(accounts.get(step.actor))
    raw_corr = correlation_ids.get(step.name)
    corr = str(raw_corr) if _present(raw_corr) else None

    if spec.journey_id == "operations" and step.name == "transition":
        action = str(actions.get("transition") or "")
        tbody = _as_dict(outcomes.get("transition_body"))
        reason_exact = _operations_transition_reason(action, tbody)
        issue_id = records.get("issue_id")
        audit_event_id = captured.get("transition_audit_event_id")
        workflow_audit_id = captured.get("workflow_audit_id")
        review_record_hash = captured.get("transition_review_record_hash")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action=action,
            entity=f"operator/store-ops/issues/{issue_id}" if _present(issue_id) else None,
            correlation_id=corr,
            event_type_prefix="operator.store_ops.issue_transition",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_exact=reason_exact,
            require_reason_exact=True,
            allowed_outcomes=frozenset({"accepted"}),
            actor_subject_id=actor,
            require_actor_subject_id=True,
            issue_id=str(issue_id) if _present(issue_id) else None,
            require_issue_id=True,
            workflow_audit_id=workflow_audit_id if _nonempty_str(workflow_audit_id) else None,
            review_record_hash=review_record_hash if _nonempty_str(review_record_hash) else None,
            require_workflow_record=True,
        )
    if spec.journey_id == "growth" and step.name == "price_action":
        price_act = str(actions.get("price_action") or "")
        plan_id = records.get("plan_id")
        audit_event_id = captured.get("price_action_audit_event_id")
        action = {
            "submit": "submit",
            "approve": str(outcomes.get("price_action_decision") or "approve"),
            "activate": "execute",
            "simulate": "simulate",
            "optimize": "run_model",
        }.get(price_act, "")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action=action,
            entity=f"priceops/plans/{plan_id}" if _present(plan_id) else None,
            correlation_id=corr,
            event_type_exact=PRICEOPS_AUDIT_EVENTS.get(price_act),
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_exact=str(outcomes.get("price_action_reason") or "").strip() or None,
            require_reason_exact=True,
            allowed_outcomes=frozenset({"accepted"}),
            plan_id=str(plan_id) if _present(plan_id) else None,
            require_plan_id=True,
            decision_id=(
                captured["price_decision_id"]
                if _nonempty_str(captured.get("price_decision_id"))
                else None
            ),
            require_decision_id=price_act == "approve",
        )
    if spec.journey_id == "growth" and step.name == "adlift_job":
        job_id = captured.get("adlift_job_id")
        audit_event_id = captured.get("adlift_audit_event_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="run_model",
            entity=f"adlift/incrementality-job/{job_id}" if _nonempty_str(job_id) else None,
            correlation_id=corr,
            event_type_prefix="adlift.incrementality_evaluated",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_digest=str(outcomes.get("adlift_job_reason_digest") or "") or None,
            require_reason_digest=True,
            allowed_outcomes=frozenset({"accepted"}),
        )
    if spec.journey_id == "expansion" and step.name == "solve":
        store_id = records.get("rebalance_store_id")
        scenario_id = records.get("scenario_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="rebalance.netplan.solved",
            entity=f"operator/network-rebalance/stores/{store_id}" if _present(store_id) else None,
            correlation_id=corr,
            event_type_prefix="rebalance.netplan.solved",
            reason_digest=str(outcomes.get("solve_reason_digest") or "") or None,
            require_reason_digest=True,
            allowed_outcomes=frozenset({"accepted"}),
            scenario_id=str(scenario_id) if _nonempty_str(scenario_id) else None,
            require_scenario_id=True,
        )
    if spec.journey_id == "expansion" and step.name == "submit":
        scenario_id = records.get("scenario_id")
        audit_event_id = captured.get("submit_audit_event_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="submit",
            entity=f"netplan/scenarios/{scenario_id}/submit" if _present(scenario_id) else None,
            correlation_id=corr,
            event_type_prefix="netplan.submitted",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_digest=str(outcomes.get("submit_reason_digest") or "") or None,
            require_reason_digest=True,
            allowed_outcomes=frozenset({"accepted"}),
            scenario_id=str(scenario_id) if _nonempty_str(scenario_id) else None,
            require_scenario_id=True,
        )
    if spec.journey_id == "expansion" and step.name == "decide":
        scenario_id = records.get("scenario_id")
        audit_event_id = captured.get("decide_audit_event_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="approved",
            entity=f"netplan/scenarios/{scenario_id}/decide" if _present(scenario_id) else None,
            correlation_id=corr,
            event_type_prefix="netplan.approved",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_digest=str(outcomes.get("approval_reason_digest") or "") or None,
            require_reason_digest=True,
            allowed_outcomes=frozenset({"accepted"}),
            scenario_id=str(scenario_id) if _nonempty_str(scenario_id) else None,
            require_scenario_id=True,
        )
    if spec.journey_id == "governance" and step.name == "decision":
        gov = _as_dict(outcomes.get("governance"))
        entity_ref = captured.get("governance_entity_ref")
        audit_event_id = captured.get("governance_audit_id")
        return ExpectedAuditBinding(
            source="durable-readback",
            actor=actor,
            action=str(gov.get("audit_action") or ""),
            entity=str(entity_ref) if _present(entity_ref) else None,
            correlation_id=corr,
            event_type_exact="operator.governance.decision",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_exact=str(gov.get("audit_reason") or "").strip() or None,
            require_reason_exact=True,
        )
    if spec.journey_id == "governance" and step.name == "export_evidence_package":
        gov_export = _as_dict(outcomes.get("governance_export"))
        export_id = captured.get("evidence_export_id")
        audit_event_id = captured.get("evidence_export_audit_event_id")
        decision_id = records.get("evidence_decision_id")
        export_package = _as_dict(
            _as_dict(_as_dict(write_readbacks).get("export_evidence_package")).get("package")
        )
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="export",
            entity=f"audit-evidence/{export_id}" if _present(export_id) else None,
            correlation_id=corr,
            event_type_exact="audit.evidence_export.v1",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            allowed_outcomes=frozenset({"success"}),
            reason_exact=str(gov_export.get("reason") or "").strip() or None,
            require_reason_exact=True,
            decision_id=str(decision_id) if _nonempty_str(decision_id) else None,
            require_decision_id=True,
            export_metadata_bindings={
                **_export_package_bindings(export_package),
                "scope.tenant_id": scope_receipt.get("tenant_id"),
            },
        )
    if spec.journey_id == "franchise" and step.name == "report":
        report_id = captured.get("report_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="report",
            entity=f"operator/shell/franchisee/reports/{report_id}" if _present(report_id) else None,
            correlation_id=corr,
            event_type_prefix="operator.shell.franchisee.report",
            reason_digest=str(outcomes.get("report_reason_digest") or "") or None,
            require_reason_digest=True,
            reason_as_digest_only=True,
            allowed_outcomes=frozenset({"accepted"}),
        )
    if spec.journey_id == "intake" and step.name == "decide":
        decide_act = str(actions.get("decide") or "")
        intake_id = records.get("intake_id")
        audit_event_id = captured.get("intake_audit_id")
        return ExpectedAuditBinding(
            source="durable-readback",
            actor=actor,
            action=f"intake.decide.{decide_act}" if _present(decide_act) else "",
            entity=str(intake_id) if _present(intake_id) else None,
            correlation_id=corr,
            event_type_exact="network_listings.intake.decided",
            event_id_exact=audit_event_id if _nonempty_str(audit_event_id) else None,
            require_event_id_exact=True,
            reason_digest=str(outcomes.get("intake_reason_digest") or "") or None,
            require_reason_digest=True,
        )
    if spec.policy is not None and step.name == spec.policy.submit.name:
        policy_data = _as_dict(policy_outcome)
        submitted = _as_dict(policy_data.get("submission"))
        authorized_probe = _as_dict(outcomes.get("policy_probe"))
        intake_id = _canonical_uuid(submitted.get("intake_id"))
        native_corr = _canonical_uuid(submitted.get("correlation_id"))
        audit_event_id = _canonical_uuid(submitted.get("audit_event_id"))
        auth_corr = policy_data.get("correlation_id")
        return ExpectedAuditBinding(
            source="platform",
            actor=actor,
            action="intake.create",
            entity=f"canonical-intakes/{intake_id}" if intake_id else None,
            correlation_id=native_corr,
            event_type_exact="intake.submitted",
            event_id_exact=audit_event_id,
            require_event_id_exact=True,
            reason_digest=str(authorized_probe.get("reason_digest") or "") or None,
            require_reason_digest=True,
            reason_as_digest_only=True,
            authorization_correlation_id=str(auth_corr) if _present(auth_corr) else None,
            allowed_outcomes=frozenset({"accepted"}),
        )
    return ExpectedAuditBinding(
        source="platform",
        actor=actor,
        action="",
        entity=None,
        correlation_id=corr,
        event_type_prefix=step.audit_event,
        allowed_outcomes=frozenset({"accepted"}),
    )


def audit_ref_matches_binding(ref: Mapping[str, Any], binding: ExpectedAuditBinding) -> bool:
    source = ref.get("source")
    if (
        not isinstance(source, str)
        or source not in DURABLE_AUDIT_SOURCES
        or source != binding.source
    ):
        return False
    event_id = ref.get("event_id")
    auth_event_id = ref.get("authorization_event_id")
    if (
        not isinstance(event_id, str)
        or not event_id.strip()
        or not isinstance(auth_event_id, str)
        or not auth_event_id.strip()
        or event_id.strip() == auth_event_id.strip()
    ):
        return False
    if binding.require_event_id_exact:
        if not _nonempty_str(binding.event_id_exact) or event_id != binding.event_id_exact:
            return False
    elif binding.event_id_exact is not None and event_id != binding.event_id_exact:
        return False
    if binding.allowed_outcomes:
        outcome = ref.get("outcome")
        if not isinstance(outcome, str) or outcome not in binding.allowed_outcomes:
            return False
    if binding.correlation_id is None or ref.get("correlation_id") != binding.correlation_id:
        return False
    if binding.authorization_correlation_id is not None:
        auth_corr = ref.get("authorization_correlation_id")
        if not isinstance(auth_corr, str) or auth_corr != binding.authorization_correlation_id:
            return False
    event_type = ref.get("event_type")
    if binding.event_type_exact is not None:
        if event_type != binding.event_type_exact:
            return False
    elif not binding.event_type_prefix or not str(event_type or "").startswith(binding.event_type_prefix):
        return False
    if binding.actor is None or ref.get("actor") != binding.actor:
        return False
    if not _present(binding.action) or ref.get("action") != binding.action:
        return False
    if not _present(binding.entity) or ref.get("entity") != binding.entity:
        return False
    if binding.require_scenario_id:
        ref_scenario_id = ref.get("scenario_id")
        if (
            not _nonempty_str(binding.scenario_id)
            or not _nonempty_str(ref_scenario_id)
            or ref_scenario_id != binding.scenario_id
        ):
            return False
    if binding.require_actor_subject_id:
        expected_actor_subject_id = _canonical_uuid(binding.actor_subject_id)
        ref_actor_subject_id = _canonical_uuid(ref.get("actor_subject_id"))
        if expected_actor_subject_id is None or ref_actor_subject_id != expected_actor_subject_id:
            return False
    if binding.require_issue_id:
        if not _nonempty_str(binding.issue_id) or ref.get("issue_id") != binding.issue_id:
            return False
    if binding.require_plan_id:
        if not _nonempty_str(binding.plan_id) or ref.get("plan_id") != binding.plan_id:
            return False
    if binding.require_decision_id:
        if not _nonempty_str(binding.decision_id) or ref.get("decision_id") != binding.decision_id:
            return False
    if binding.export_metadata_bindings is not None:
        metadata = {
            name: ref[name] for name in GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT if name in ref
        }
        if export_field_contract_violations(
            metadata, GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT, label="audit", exact_keys=True
        ) or export_field_binding_violations(
            metadata,
            GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT,
            binding.export_metadata_bindings,
            label="audit",
        ):
            return False
    if binding.require_workflow_record:
        ref_wf_id = ref.get("workflow_audit_id")
        ref_hash = ref.get("review_record_hash")
        if (
            not _nonempty_str(binding.workflow_audit_id)
            or not _nonempty_str(ref_wf_id)
            or ref_wf_id != binding.workflow_audit_id
            or not _nonempty_str(binding.review_record_hash)
            or not _nonempty_str(ref_hash)
            or ref_hash != binding.review_record_hash
        ):
            return False
    if binding.reason_as_digest_only:
        raw_reason = ref.get("reason")
        if raw_reason is not None and str(raw_reason).strip():
            return False
        ref_digest = ref.get("reason_digest")
        if (
            binding.reason_digest is None
            or not DIGEST_PATTERN.fullmatch(binding.reason_digest)
            or not isinstance(ref_digest, str)
            or ref_digest != binding.reason_digest
        ):
            return False
        return True
    reason = ref.get("reason")
    if not isinstance(reason, str) or not reason.strip() or reason != reason.strip():
        return False
    if binding.require_reason_exact:
        if binding.reason_exact is None or reason != binding.reason_exact:
            return False
    elif binding.reason_exact is not None and reason != binding.reason_exact:
        return False
    if binding.require_reason_digest:
        if (
            binding.reason_digest is None
            or not DIGEST_PATTERN.fullmatch(binding.reason_digest)
            or outcome_content_digest({"reason": reason}) != binding.reason_digest
        ):
            return False
    elif binding.reason_digest is not None and (
        not DIGEST_PATTERN.fullmatch(binding.reason_digest)
        or outcome_content_digest({"reason": reason}) != binding.reason_digest
    ):
        return False
    return True


def _served_binding_problems(
    label: str, stored: Any, bindings: Mapping[str, str], variables: Mapping[str, Any]
) -> list[str]:
    """Re-evaluate the runner's response bindings on the values it recorded."""

    if not isinstance(stored, dict) or set(stored) != set(bindings):
        return [f"{label} served identifiers missing"]
    wrong: list[str] = []
    for path, template in bindings.items():
        try:
            ok = _binding_matches(path, stored[path], render(template, variables, quote=False))
        except KeyError:
            ok = False
        if not ok:
            wrong.append(path)
    return [f"{label} served identifiers differ: {wrong}"] if wrong else []


def journey_receipt_problems(spec: JourneySpec, entry: Mapping[str, Any]) -> list[str]:
    if not entry:
        return ["journey receipt missing"]
    problems: list[str] = []
    if entry.get("status") != STATUS_PASSED:
        problems.append(f"status={entry.get('status')}")
    if entry.get("journey") != spec.journey_id or entry.get("selector") != spec.selector:
        problems.append(f"selector={entry.get('selector')}")
    if entry.get("preflight_passed") is not True:
        problems.append("preflight not passed")
    actor = _as_dict(entry.get("actor"))
    subjects = _as_dict(actor.get("subjects"))
    scope = _as_dict(entry.get("scope"))
    (
        scope_tenant,
        scope_foreign_tenant,
        scope_actors,
        scope_account_ids,
        records,
        scope_foreign,
        scope_approval_ref,
        scope_blockers,
    ) = _validate_scope_identity(spec, scope)
    for _, detail in scope_blockers:
        problems.append(f"scope: {detail}")
    actor_tenant = _canonical_uuid(actor.get("tenant_id"))
    if actor_tenant is None:
        problems.append("actor tenant missing")
    elif (
        scope_tenant is None
        or scope.get("tenant_id") != scope_tenant
        or actor_tenant != scope_tenant
        or actor.get("tenant_id") != scope_tenant
    ):
        problems.append("actor/scope tenant mismatch")
    missing_actors = [slot for slot in spec.actors if not _nonempty_str(subjects.get(slot))]
    if missing_actors:
        problems.append(f"actor subjects missing for {missing_actors}")
    elif any(subjects.get(slot) != scope_actors.get(slot) for slot in spec.actors):
        problems.append("actor/scope subjects mismatch")
    actor_account_ids = _as_dict(actor.get("account_ids"))
    raw_scope_account_ids = _as_dict(scope.get("account_ids"))
    if any(
        scope_account_ids.get(slot) is None
        or raw_scope_account_ids.get(slot) != scope_account_ids.get(slot)
        or actor_account_ids.get(slot) != scope_account_ids.get(slot)
        for slot in spec.actors
    ):
        problems.append("actor/scope account_ids mismatch")
    if actor.get("operator_role") != (spec.operator_role or None):
        problems.append("actor operator_role mismatch")
    verified_roles = _as_dict(actor.get("verified_business_roles"))
    for slot in spec.actors:
        values = verified_roles.get(slot)
        roles = (
            set(values)
            if isinstance(values, list) and all(isinstance(value, str) for value in values)
            else set()
        )
        if not _slot_business_roles_authorized(spec, slot, roles):
            problems.append(f"authoritative business roles missing for {slot}")
    if "invitation_provenance" in actor:
        inv_prov = actor.get("invitation_provenance")
        if not isinstance(inv_prov, Mapping) or any(
            not isinstance(inv_prov.get(slot), Mapping)
            or inv_prov[slot].get("status") != "VERIFIED"
            or inv_prov[slot].get("evidence_class") == EVIDENCE_SIMULATED
            for slot in spec.actors
        ):
            problems.append("business invitation provenance invalid or simulated")
    if spec.requires_named_approval and (
        not _nonempty_str(actor.get("approval_ref"))
        or actor.get("approval_ref") != scope_approval_ref
    ):
        problems.append("named approval reference missing")
    authorized_actions = _as_dict(scope.get("authorized_actions"))
    if any(
        not isinstance(authorized_actions.get(key), str)
        or authorized_actions[key] not in allowed
        for key, allowed in spec.writes_allowed.items()
    ):
        problems.append("scope authorized_actions missing or invalid")
    before = _as_dict(entry.get("before"))
    after = _as_dict(entry.get("after"))
    expected_record = records.get(spec.record_key)
    before_state_dict = before.get("state")
    after_state_dict = after.get("state")
    if (
        not before
        or not after
        or not _nonempty_str(before.get("record_id"))
        or not _nonempty_str(after.get("record_id"))
        or not _nonempty_str(expected_record)
        or str(before.get("record_id")) != str(expected_record)
        or before.get("record_id") != after.get("record_id")
    ):
        problems.append("before/after record identity missing or different")
    elif (
        not isinstance(before_state_dict, dict)
        or not isinstance(after_state_dict, dict)
        or set(before_state_dict) != set(spec.state_paths)
        or set(after_state_dict) != set(spec.state_paths)
    ):
        problems.append("before/after state missing or incomplete")
    elif before_state_dict == after_state_dict:
        problems.append("record state unchanged")
    # The runner refuses these states before any write; so must the receipt.
    refused_before = [
        path
        for path, (allowed, _) in spec.allowed_values.items()
        if not allowed_value_served(_as_dict(before_state_dict).get(path), allowed)
    ]
    if refused_before:
        problems.append(f"state before the write does not admit it: {refused_before}")
    missing_before = [
        path
        for path in (*spec.provenance_paths, *spec.model_provenance_paths)
        if path in spec.state_paths and not _present(_as_dict(before_state_dict).get(path))
    ]
    if missing_before:
        problems.append(f"state before the write lacks provenance: {missing_before}")
    state_markers = find_surrogate_values(
        {"before": before_state_dict, "after": after_state_dict}
    )
    if state_markers:
        problems.append(f"before/after state is not live: {state_markers[:5]}")
    raw_audit_refs = entry.get("audit_refs")
    audit_refs = [ref for ref in raw_audit_refs if isinstance(ref, dict)] if isinstance(raw_audit_refs, list) else []
    captures = _as_dict(entry.get("captured"))
    outcomes = _as_dict(scope.get("authorized_outcomes"))
    correlation_ids = _as_dict(entry.get("correlation_ids"))
    if spec.journey_id == "intake":
        before_state = _as_dict(before.get("state"))
        after_state = _as_dict(after.get("state"))
        version = captures.get("intake_version")
        before_version = before_state.get("version")
        after_version = after_state.get("version")
        if (type(version) is not int or version < 1
                or type(before_version) is not int or before_version != version
                or type(after_version) is not int or after_version != version + 1
                or type(captures.get("intake_post_version")) is not int
                or captures.get("intake_post_version") != after_version
                or captures.get("intake_post_stage") != after_state.get("stage")
                or "intake_post_target_listing_id" not in captures
                or captures.get("intake_post_target_listing_id")
                != after_state.get("matchResult.targetListingId")):
            problems.append("observed legacy Intake decision version missing or different")
        if any(
            not _nonempty_str(captures.get(capture))
            or captures.get(capture) != after_state.get(key)
            for capture, key in (
                ("intake_source_id", "sourceId"),
                ("intake_policy", "policy"),
                ("intake_method", "intakeMethod"),
            )
        ):
            problems.append("captured intake source, policy or method differs from the decision")
        audit_id = captures.get("intake_audit_id")
        prior_audits = before_state.get("auditEvents")
        audits = after_state.get("auditEvents")
        matched_audits = (
            [item for item in audits if item.get("id") == audit_id]
            if _object_rows(audits)
            else []
        )
        audit_row = matched_audits[0] if len(matched_audits) == 1 else {}
        audit_meta = _as_dict(audit_row.get("metadata"))
        action = str(_as_dict(scope.get("authorized_actions")).get("decide") or "")
        account = _as_dict(scope.get("account_ids")).get("primary")
        audit_reason = str(audit_meta.get("reason") or "").strip()
        expected_reason_digest = str(outcomes.get("intake_reason_digest") or "")
        audit_bound = (
            _present(audit_id)
            and captures.get("intake_post_audit_id") == audit_id
            and _object_rows(prior_audits)
            and _object_rows(audits)
            and all(item.get("id") != audit_id for item in prior_audits)
            and _canonical_uuid(account) is not None
            and audit_row.get("actorName") == account
            and _present(action)
            and audit_row.get("action") == f"intake.decide.{action}"
            and audit_row.get("targetId") == records.get("intake_id")
            and audit_row.get("correlationId") == _as_dict(entry.get("correlation_ids")).get("decide")
            and bool(audit_reason)
            and bool(DIGEST_PATTERN.fullmatch(expected_reason_digest))
            and outcome_content_digest({"reason": audit_reason}) == expected_reason_digest
            and any(
                ref.get("write") == "decide" and ref.get("event_id") == audit_id
                for ref in audit_refs
            )
        )
        if not audit_bound:
            problems.append("durable intake decision audit binding missing")
        outcome_ok = intake_decision_outcome_valid(
            action=action,
            before_state=before_state,
            after_state=after_state,
            scoped_target_listing_id=records.get("target_listing_id"),
        )
        if not outcome_ok:
            problems.append("durable intake decision outcome mismatch")
        if action in {"create", "revise", "duplicate"} and not (
            captures.get("intake_target_listing_id")
            == after_state.get("matchResult.targetListingId")
            and intake_target_listing_valid(
                action=action,
                before_listing=captures.get("intake_target_before"),
                after_listing=captures.get("intake_target_after"),
                target_listing_id=captures.get("intake_target_listing_id"),
                tenant_id=scope.get("tenant_id"),
                source_id=before_state.get("sourceId"),
                snapshot_id=before_state.get("snapshotId"),
                intake_facts=captures.get("intake_effective_facts"),
                audit_metadata=audit_meta,
            )
        ):
            problems.append("durable intake target listing source evidence missing or different")
    if spec.journey_id == "operations":
        isolation = _as_dict(captures.get("cross_tenant_issue"))
        owner_grant = _as_dict(_as_dict(actor.get("verified_grants")).get("foreign_reader"))
        isolation_problems = [
            *cross_tenant_issue_refusal_problems(isolation.get("refusal")),
            *cross_tenant_issue_owner_problems(
                isolation, foreign=scope_foreign, foreign_tenant_id=scope_foreign_tenant
            ),
        ]
        if _as_dict(isolation.get("owner_read")).get("correlation_id") != owner_grant.get(
            "correlation_id"
        ):
            isolation_problems.append("owner_read is not the foreign reader's granted read")
        if isolation_problems:
            problems.append(f"cross-tenant issue isolation not proven: {isolation_problems[:4]}")
        before_state, after_state = _as_dict(before.get("state")), _as_dict(after.get("state"))
        action = _as_dict(scope.get("authorized_actions")).get("transition")
        body = outcomes.get("transition_body")
        captured_store = captures.get("issue_store_id")
        scoped_store = records.get("store_id")
        store_bound = (
            _nonempty_str(captured_store)
            and before_state.get("issue.storeId") == after_state.get("issue.storeId") == captured_store
            and (not _nonempty_str(scoped_store) or captured_store == scoped_store)
            and (not isinstance(body, dict) or "storeId" not in body or body.get("storeId") == captured_store)
            and (not isinstance(body, dict) or "issueId" not in body or body.get("issueId") == records.get("issue_id"))
        )
        before_core = {k: before_state.get(k) for k in OPERATIONS_CORE_KEYS}
        after_core = {k: after_state.get(k) for k in OPERATIONS_CORE_KEYS}
        expected_reason = _operations_transition_reason(action, body) if isinstance(body, dict) else None
        history_key = "issue.outcomeReviews" if action == "outcome" else "issue.workflowRecords"
        other_key = "issue.workflowRecords" if action == "outcome" else "issue.outcomeReviews"
        rec_ok, rec, rec_hash = _operations_workflow_record_valid(
            action=action,
            before_rows=before_state.get(history_key),
            after_rows=after_state.get(history_key),
            before_other=before_state.get(other_key),
            after_other=after_state.get(other_key),
            before_replies=before_state.get("issue.replyReviews"),
            after_replies=after_state.get("issue.replyReviews"),
            workflow_audit_id=captures.get("workflow_audit_id"),
            expected_audit_event_id=captures.get("transition_audit_event_id"),
            issue_id=records.get("issue_id"),
            store_id=captured_store,
            expected_actor=_as_dict(scope.get("account_ids")).get("primary"),
            expected_correlation_id=correlation_ids.get("transition"),
            expected_reason=expected_reason,
        )
        if (
            not store_bound
            or not isinstance(body, dict)
            or expected_reason is None
            or not operations_transition_admissible(
                before_state,
                str(action),
                body,
                issue_id=records.get("issue_id"),
                store_id=captured_store,
            )
            or after_core != operations_expected_state(before_core, str(action), body)
            or not rec_ok
            or rec is None
            or not _nonempty_str(rec_hash)
            or captures.get("transition_review_record_hash") != rec_hash
        ):
            problems.append("authorized StoreOps transition outcome missing or different")
    if spec.journey_id == "growth":
        action = str(_as_dict(scope.get("authorized_actions")).get("price_action") or "")
        if not priceops_outcome_valid(
            _as_dict(before.get("state")),
            _as_dict(after.get("state")),
            action=action,
            expected_actor=_as_dict(scope.get("account_ids")).get("primary"),
            expected_reason=outcomes.get("price_action_reason"),
            decision=outcomes.get("price_action_decision"),
            correlation_id=correlation_ids.get("price_action"),
        ):
            problems.append("authorized PriceOps transition outcome missing or different")
        if not priceops_approvals_valid(
            _as_dict(before.get("state")),
            _as_dict(after.get("state")),
            action=action,
            decision=outcomes.get("price_action_decision"),
            plan_id=records.get("plan_id"),
            expected_actor=_as_dict(scope.get("account_ids")).get("primary"),
            expected_reason=outcomes.get("price_action_reason"),
            written_record=captures.get("price_approval_record"),
        ) or (
            action == "approve"
            and captures.get("price_decision_id")
            != _as_dict(captures.get("price_approval_record")).get("decision_id")
        ):
            problems.append("durable PriceOps approval decision or separation missing or different")
        if not priceops_held_optimization_ok(
            _as_dict(before.get("state")),
            action=action,
            decision=outcomes.get("price_action_decision"),
            plan_id=records.get("plan_id"),
        ):
            problems.append("PriceOps optimization moved by this action is not this plan's own")
        if not priceops_result_valid(
            _as_dict(before.get("state")),
            _as_dict(after.get("state")),
            action=action,
            plan_id=records.get("plan_id"),
            expected_actor=_as_dict(scope.get("account_ids")).get("primary"),
            correlation_id=correlation_ids.get("price_action"),
            written_result=captures.get("price_action_result"),
        ):
            problems.append("durable PriceOps computed result missing or different")
    if spec.journey_id == "governance":
        identifier = captures.get("decision_id")
        before_state, after_state = _as_dict(before.get("state")), _as_dict(after.get("state"))
        old, rows = before_state.get("decisions"), after_state.get("decisions")
        matches = [row for row in rows if row.get("id") == identifier] if _object_rows(rows) else []
        fresh = _present(identifier) and _object_rows(old) and _object_rows(rows) and all(row.get("id") != identifier for row in old)
        row = matches[0] if len(matches) == 1 else {}
        action = str(_as_dict(scope.get("authorized_actions")).get("decision") or "")
        expected = governance_outcome(action, {})
        authorized = _as_dict(outcomes.get("governance"))
        account = _as_dict(scope.get("account_ids")).get("primary")
        before_entity_ref = before_state.get("approvals[id={record.approval_id}].entityRef")
        after_entity_ref = after_state.get("approvals[id={record.approval_id}].entityRef")
        expected_entity_ref = (
            before_entity_ref.strip()
            if _nonempty_str(before_entity_ref)
            else records.get("approval_id")
        )
        entity_ref_bound = (
            after_entity_ref == before_entity_ref
            and (before_entity_ref is None or _nonempty_str(before_entity_ref))
            and captures.get("governance_entity_ref") == expected_entity_ref
        )
        bound = (
            action in {"approve", "return", "reject"}
            and entity_ref_bound
            and _canonical_uuid(account) is not None and row.get("actor") == account
            and row.get("approvalId") == records.get("approval_id")
            and row.get("finalDecision") == expected["final_decision"]
            and after_state.get(spec.state_paths[0]) == expected["status"]
            and _present(row.get("reason")) and row.get("reason") == authorized.get("reason")
            and _present(row.get("decidedAt"))
        )
        audit_id = captures.get("governance_audit_id")
        prior_audits, audits = before_state.get("auditRows"), after_state.get("auditRows")
        matched_audits = [item for item in audits if item.get("id") == audit_id] if _object_rows(audits) else []
        audit_row = matched_audits[0] if len(matched_audits) == 1 else {}
        audit_bound = (
            _present(audit_id)
            and _object_rows(prior_audits)
            and _object_rows(audits)
            and all(item.get("id") != audit_id for item in prior_audits)
            and _present(expected_entity_ref)
            and audit_row.get("category") == "approval" and audit_row.get("actor") == account
            and audit_row.get("action") == expected["audit_action"]
            and audit_row.get("entityRef") == expected_entity_ref
            and audit_row.get("correlationId") == _as_dict(entry.get("correlation_ids")).get("decision")
            and str(audit_row.get("reason") or "") == authorized.get("audit_reason")
            and authorized.get("audit_reason") == authorized.get("reason")
            and any(ref.get("write") == "decision" and ref.get("event_id") == audit_id for ref in audit_refs)
        )
        if not fresh or not bound or not audit_bound:
            problems.append("durable governance decision/action/actor/audit binding missing")
        gov_export_raw = outcomes.get("governance_export")
        gov_export_dict = _as_dict(gov_export_raw)
        decision_id = records.get("evidence_decision_id")
        export_problems = (
            _governance_export_outcome_problems(gov_export_raw, expected_decision_id=decision_id)
            if isinstance(gov_export_raw, Mapping)
            else ["governance export outcome missing"]
        )
        expected_export = dict(gov_export_dict) if not export_problems else {}
        exporter_account = _as_dict(scope.get("account_ids")).get("exporter")
        foreign_exporter_account = _as_dict(scope.get("account_ids")).get("foreign_exporter")
        export_id = captures.get("evidence_export_id")
        exporter_read = _as_dict(captures.get("exporter_read"))
        exporter_readback = _as_dict(captures.get("exporter_readback"))
        before_exports = exporter_read.get("exports")
        after_exports = exporter_readback.get("exports")
        before_op_packages = exporter_read.get("operator_packages")
        after_op_packages = exporter_readback.get("operator_packages")
        before_foreign_op_packages = _as_dict(
            captures.get("foreign_exporter_read")
        ).get("operator_packages")
        after_foreign_exports = exporter_readback.get("foreign_exports")
        after_foreign_op_packages = exporter_readback.get("foreign_operator_packages")
        # The runner validated the served reply with this same function before saving it.
        export_post = validate_governance_export_response_metadata(
            _as_dict(entry.get("write_readbacks")).get("export_evidence_package"),
            tenant_id=scope_tenant,
            expected_actor=exporter_account,
            expected_actor_roles=verified_roles.get("exporter"),
            expected_correlation_id=correlation_ids.get("export_evidence_package"),
            expected_source_digest=exporter_read.get("source_digest"),
            expected_export=expected_export,
        )
        export_package = _as_dict(export_post.evidence.get("package"))
        if (
            export_problems
            or not export_post.ok
            or _canonical_uuid(exporter_account) is None
            or exporter_account == account
            or any(captures.get(name) != value for name, value in export_post.captured.items())
        ):
            problems.append("canonical governance audit evidence export/exporter/audit binding missing")
        exporter_grant = _as_dict(_as_dict(actor.get("verified_grants")).get("exporter"))
        foreign_exporter_grant = _as_dict(
            _as_dict(actor.get("verified_grants")).get("foreign_exporter")
        )
        foreign_exporter_read = _as_dict(captures.get("foreign_exporter_read"))
        before_foreign_exports = foreign_exporter_read.get("exports")
        before_home_count = exporter_read.get("tenant_retained_count")
        before_home_digest = exporter_read.get("tenant_retained_digest")
        before_foreign_count = foreign_exporter_read.get("tenant_retained_count")
        before_foreign_digest = foreign_exporter_read.get("tenant_retained_digest")
        foreign_decision_id = _as_dict(scope.get("foreign_records")).get("evidence_decision_id")
        exporter_rb_decision = _as_dict(exporter_readback.get("served_decision"))
        export_corr = correlation_ids.get("export_evidence_package")
        rb_home_ledger = _as_dict(exporter_readback.get("home_ledger"))
        rb_foreign_ledger = _as_dict(exporter_readback.get("foreign_ledger"))
        rb_foreign_audit = _as_dict(exporter_readback.get("foreign_audit"))
        foreign_period_start = _parse_iso_datetime(foreign_exporter_read.get("period_start"))
        foreign_period_end = _parse_iso_datetime(foreign_exporter_read.get("period_end"))
        cross_refusal_cap = _as_dict(captures.get("cross_tenant_export_denied"))
        cross_exports = cross_refusal_cap.get("exporter_exports")
        cross_op_packages = cross_refusal_cap.get("exporter_operator_packages")
        cross_foreign_exports = cross_refusal_cap.get("foreign_exports")
        cross_foreign_op_packages = cross_refusal_cap.get("foreign_operator_packages")
        gate_pre_home_canon = evaluate_governance_export_history(
            before_exports,
            operator_format=False,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
            ],
            recorded_count=exporter_read.get("count"),
            require_recorded_count=True,
            label="gate_preflight_home_canonical",
        )
        gate_pre_home_op = evaluate_governance_export_history(
            before_op_packages,
            operator_format=True,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=exporter_account,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
            ],
            recorded_count=exporter_read.get("operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=exporter_read.get("operator_packages_correlation_id"),
            require_recorded_correlation_id=True,
            prev_sequence_rows=before_exports,
            prev_sequence_operator=False,
            label="gate_preflight_home_operator",
        )
        gate_pre_foreign_canon = evaluate_governance_export_history(
            before_foreign_exports,
            operator_format=False,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=decision_id,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
            ],
            recorded_count=foreign_exporter_read.get("count"),
            require_recorded_count=True,
            label="gate_preflight_foreign_canonical",
        )
        gate_pre_foreign_op = evaluate_governance_export_history(
            before_foreign_op_packages,
            operator_format=True,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=decision_id,
            expected_actor=foreign_exporter_account,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
            ],
            recorded_count=foreign_exporter_read.get("operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=foreign_exporter_read.get(
                "operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            prev_sequence_rows=before_foreign_exports,
            prev_sequence_operator=False,
            label="gate_preflight_foreign_operator",
        )
        gate_after_home_canon = evaluate_governance_export_history(
            after_exports,
            operator_format=False,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
                (after_foreign_exports, False),
                (after_foreign_op_packages, True),
            ],
            recorded_count=exporter_readback.get("count"),
            require_recorded_count=True,
            baseline_rows=before_exports,
            prev_same_format_rows=cross_exports,
            prev_sequence_rows=cross_op_packages,
            prev_sequence_operator=True,
            expected_new_export=export_package,
            label="gate_readback_home_canonical",
        )
        gate_after_home_op = evaluate_governance_export_history(
            after_op_packages,
            operator_format=True,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=exporter_account,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
                (after_foreign_exports, False),
                (after_foreign_op_packages, True),
            ],
            status=exporter_readback.get("operator_packages_status"),
            recorded_count=exporter_readback.get("operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=exporter_readback.get(
                "operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            baseline_rows=before_op_packages,
            prev_same_format_rows=cross_op_packages,
            prev_sequence_rows=after_exports,
            prev_sequence_operator=False,
            expected_new_export=export_package,
            label="gate_readback_home_operator",
        )
        gate_after_foreign_canon = evaluate_governance_export_history(
            after_foreign_exports,
            operator_format=False,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=decision_id,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (after_exports, False),
                (after_op_packages, True),
            ],
            status=exporter_readback.get("foreign_exports_status"),
            recorded_count=exporter_readback.get("foreign_exports_count"),
            require_recorded_count=True,
            baseline_rows=before_foreign_exports,
            prev_same_format_rows=cross_foreign_exports,
            prev_sequence_rows=cross_foreign_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="gate_readback_foreign_canonical",
        )
        gate_after_foreign_op = evaluate_governance_export_history(
            after_foreign_op_packages,
            operator_format=True,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=decision_id,
            expected_actor=foreign_exporter_account,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (after_exports, False),
                (after_op_packages, True),
            ],
            status=exporter_readback.get("foreign_operator_packages_status"),
            recorded_count=exporter_readback.get("foreign_operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=exporter_readback.get(
                "foreign_operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            baseline_rows=before_foreign_op_packages,
            prev_same_format_rows=cross_foreign_op_packages,
            prev_sequence_rows=after_foreign_exports,
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="gate_readback_foreign_operator",
        )
        exporter_views_ok = (
            gate_pre_home_canon.ok
            and gate_pre_home_op.ok
            and gate_pre_foreign_canon.ok
            and gate_pre_foreign_op.ok
            and gate_after_home_canon.ok
            and gate_after_home_op.ok
            and gate_after_foreign_canon.ok
            and gate_after_foreign_op.ok
            and _nonempty_str(exporter_read.get("correlation_id"))
            and exporter_read.get("correlation_id") == exporter_grant.get("correlation_id")
            and _nonempty_str(exporter_read.get("sources_correlation_id"))
            and exporter_read.get("decision_id") == decision_id
            and exporter_read.get("decision_version") == expected_export.get("expected_decision_version")
            and isinstance(exporter_read.get("source_digest"), str)
            and bool(HEX64_PATTERN.fullmatch(exporter_read["source_digest"]))
            and _nonempty_str(exporter_read.get("ledger_correlation_id"))
            and type(before_home_count) is int
            and before_home_count >= 0
            and isinstance(before_home_digest, str)
            and bool(HEX64_PATTERN.fullmatch(before_home_digest))
            and _ledger_observer_coverage_complete(exporter_read.get("observer_coverage"))
            and _nonempty_str(foreign_exporter_read.get("correlation_id"))
            and foreign_exporter_read.get("correlation_id")
            == foreign_exporter_grant.get("correlation_id")
            and _nonempty_str(foreign_exporter_read.get("sources_correlation_id"))
            and foreign_exporter_read.get("decision_id") == foreign_decision_id
            and type(foreign_exporter_read.get("decision_version")) is int
            and foreign_exporter_read["decision_version"] >= 1
            and foreign_period_start is not None
            and foreign_period_end is not None
            and foreign_period_start <= foreign_period_end
            and isinstance(foreign_exporter_read.get("source_digest"), str)
            and bool(HEX64_PATTERN.fullmatch(foreign_exporter_read["source_digest"]))
            and _nonempty_str(foreign_exporter_read.get("ledger_correlation_id"))
            and type(before_foreign_count) is int
            and before_foreign_count >= 0
            and isinstance(before_foreign_digest, str)
            and bool(HEX64_PATTERN.fullmatch(before_foreign_digest))
            and _ledger_observer_coverage_complete(foreign_exporter_read.get("observer_coverage"))
            and exporter_readback.get("export_id") == export_id
            and _nonempty_str(exporter_readback.get("correlation_id"))
            and exporter_rb_decision.get("correlation_id") == exporter_readback.get("correlation_id")
            and _nonempty_str(exporter_rb_decision.get("event_id"))
            and exporter_rb_decision.get("outcome") == "allow"
            and scope_tenant is not None
            and exporter_rb_decision.get("tenant_id") == scope_tenant
            and _canonical_uuid(exporter_account) is not None
            and exporter_rb_decision.get("account_ref") == exporter_account
            and decision_authorizes(
                exporter_rb_decision.get("action"),
                exporter_rb_decision.get("resource"),
                expected_authorization(grant_step(spec, "exporter")),
            )
            and rb_home_ledger.get("status") == 200
            and scope_tenant is not None
            and rb_home_ledger.get("tenant_id") == scope_tenant
            and _nonempty_str(export_corr)
            and rb_home_ledger.get("correlation_id") == export_corr
            and type(rb_home_ledger.get("correlation_match_count")) is int
            and rb_home_ledger.get("correlation_match_count") == 1
            and rb_home_ledger.get("correlation_export_ids") == [export_id]
            and type(rb_home_ledger.get("tenant_retained_count")) is int
            and rb_home_ledger.get("tenant_retained_count") == before_home_count + 1
            and isinstance(rb_home_ledger.get("tenant_retained_digest"), str)
            and bool(HEX64_PATTERN.fullmatch(rb_home_ledger["tenant_retained_digest"]))
            and rb_home_ledger["tenant_retained_digest"] != before_home_digest
            and _ledger_observer_coverage_complete(rb_home_ledger.get("observer_coverage"))
            and rb_foreign_ledger.get("status") == 200
            and scope_foreign_tenant is not None
            and rb_foreign_ledger.get("tenant_id") == scope_foreign_tenant
            and rb_foreign_ledger.get("correlation_id") == export_corr
            and type(rb_foreign_ledger.get("correlation_match_count")) is int
            and rb_foreign_ledger.get("correlation_match_count") == 0
            and rb_foreign_ledger.get("correlation_export_ids") == []
            and type(rb_foreign_ledger.get("tenant_retained_count")) is int
            and rb_foreign_ledger.get("tenant_retained_count") == before_foreign_count
            and rb_foreign_ledger.get("tenant_retained_digest") == before_foreign_digest
            and _ledger_observer_coverage_complete(rb_foreign_ledger.get("observer_coverage"))
            and rb_foreign_audit.get("status") == 200
            and rb_foreign_audit.get("tenant_id") == scope_foreign_tenant
            and rb_foreign_audit.get("correlation_id") == export_corr
            and type(rb_foreign_audit.get("export_audit_event_count")) is int
            and rb_foreign_audit.get("export_audit_event_count") == 0
            and type(rb_foreign_audit.get("foreign_allow_event_count")) is int
            and rb_foreign_audit.get("foreign_allow_event_count") == 0
            and _nonempty_str(exporter_read.get("operator_packages_correlation_id"))
            and _nonempty_str(foreign_exporter_read.get("operator_packages_correlation_id"))
            and _nonempty_str(exporter_readback.get("operator_packages_correlation_id"))
            and _nonempty_str(exporter_readback.get("foreign_exports_correlation_id"))
            and _nonempty_str(exporter_readback.get("foreign_operator_packages_correlation_id"))
        )
        if not exporter_views_ok:
            problems.append("exporter's own canonical evidence exports readback missing or different")
    if spec.journey_id in {"expansion", "franchise"}:
        approval = spec.journey_id == "expansion"
        id_key, list_key = ("approval_id", "approvals") if approval else ("reportId", "reports")
        identifier = captures.get("approval_id" if approval else "report_id")
        before_rows = _as_dict(before.get("state")).get(list_key)
        after_rows = _as_dict(after.get("state")).get(list_key)
        matched = [row for row in after_rows if row.get(id_key) == identifier] if _object_rows(after_rows) else []
        solved_rows = captures.get("solved_approvals")
        submitted_rows = captures.get("submitted_approvals")
        if approval:
            fresh = netplan_approvals_history_valid(
                before_rows=before_rows,
                solved_rows=solved_rows,
                submitted_rows=submitted_rows,
                after_rows=after_rows,
                approval_id=identifier,
            )
        else:
            fresh = (
                _present(identifier)
                and _object_rows(before_rows)
                and _object_rows(after_rows)
                and all(row.get(id_key) != identifier for row in before_rows)
            )
        row = matched[0] if len(matched) == 1 else {}
        accounts = _as_dict(scope.get("account_ids"))
        if approval:
            pre_state, post_state = _as_dict(before.get("state")), _as_dict(after.get("state"))
            pre_proof = {**_as_dict(pre_state.get("approval_disclosure_readiness")), "checked_at": captures.get("disclosure_checked_at_before")}
            post_proof = {**_as_dict(post_state.get("approval_disclosure_readiness")), "checked_at": captures.get("disclosure_checked_at_after")}
            pre_payload = {
                "selected_candidate_id": pre_state.get("selected_candidate_id"),
                "model_version": pre_state.get("model_version"),
                "approval_disclosure_readiness": pre_proof,
                "solve": {
                    "scenario_id": pre_state.get("solve.scenario_id"),
                    "model_version": pre_state.get("solve.model_version"),
                    "problem_hash": pre_state.get("solve.problem_hash"),
                    "is_stale": pre_state.get("solve.is_stale"),
                    "execution_metadata": {
                        "lease_admissibility": pre_state.get(
                            "solve.execution_metadata.lease_admissibility"
                        )
                    },
                },
            }
            post_exec_meta: dict[str, Any] = {
                "lease_admissibility": post_state.get(
                    "solve.execution_metadata.lease_admissibility"
                ),
            }
            if "solve.execution_metadata.mode" in post_state and post_state.get("solve.execution_metadata.mode") is not None:
                post_exec_meta["mode"] = post_state.get("solve.execution_metadata.mode")
            if "solve.execution_metadata.model_version" in post_state and post_state.get("solve.execution_metadata.model_version") is not None:
                post_exec_meta["model_version"] = post_state.get("solve.execution_metadata.model_version")
            if "solve.execution_metadata.feature_version" in post_state and post_state.get("solve.execution_metadata.feature_version") is not None:
                post_exec_meta["feature_version"] = post_state.get("solve.execution_metadata.feature_version")
            if (
                post_state.get("solve.execution_metadata.engines.authoritative.contract_version")
                is not None
                or post_state.get("solve.execution_metadata.engines.authoritative.status")
                is not None
            ):
                post_exec_meta["engines"] = {
                    "authoritative": {
                        "contract_version": post_state.get(
                            "solve.execution_metadata.engines.authoritative.contract_version"
                        ),
                        "status": post_state.get(
                            "solve.execution_metadata.engines.authoritative.status"
                        ),
                    }
                }
            post_solve = {
                "result": {
                    "solver_status": post_state.get("solve.result.solver_status"),
                    "solver_version": post_state.get("solve.result.solver_version"),
                    "infeasible": post_state.get("solve.result.infeasible"),
                    "modelled_constraint_classes": post_state.get(
                        "solve.result.modelled_constraint_classes"
                    ),
                    "unmodelled_constraint_classes": post_state.get(
                        "solve.result.unmodelled_constraint_classes"
                    ),
                },
                "execution_metadata": post_exec_meta,
            }
            post_payload = {
                "selected_candidate_id": post_state.get("selected_candidate_id"),
                "model_version": post_state.get("model_version"),
                "approval_disclosure_readiness": post_proof,
                "solve": {
                    "scenario_id": post_state.get("solve.scenario_id"),
                    "model_version": post_state.get("solve.model_version"),
                    "problem_hash": post_state.get("solve.problem_hash"),
                    "is_stale": post_state.get("solve.is_stale"),
                    **post_solve,
                },
            }
            solved_at = captures.get("solve_completed_at")
            time_problems = _netplan_prior_solve_time_problems(
                before_solved_at=pre_state.get("solve.solved_at"),
                previous_completed_at=captures.get("previous_solve_completed_at"),
            )
            if _parse_aware_datetime(solved_at) is None:
                time_problems.append(f"solve_completed_at={solved_at!r}")
            if time_problems:
                problems.append(f"solve time not comparable in UTC: {time_problems}")
            cap_modelled = _nonempty_string_list(captures.get("solve_modelled_classes"))
            cap_unmodelled = _nonempty_string_list(captures.get("solve_unmodelled_classes"))
            post_modelled = _nonempty_string_list(
                post_state.get("solve.result.modelled_constraint_classes")
            )
            post_unmodelled = _nonempty_string_list(
                post_state.get("solve.result.unmodelled_constraint_classes")
            )
            prerequisite_bound = (
                not find_netplan_simulated_lease_markers(pre_state)
                and not find_netplan_simulated_lease_markers(post_state)
                and not find_netplan_simulated_lease_markers(captures)
                and post_state.get("correlation_id") == pre_state.get("correlation_id")
                and netplan_status_history_valid(
                    stage="approved",
                    before_history=pre_state.get("status_history"),
                    solved_history=captures.get("solved_history"),
                    submitted_history=captures.get("submitted_history"),
                    after_history=post_state.get("status_history"),
                    scenario_correlation_id=pre_state.get("correlation_id"),
                    primary_actor=accounts.get("primary"),
                    solve_reason_digest=outcomes.get("solve_reason_digest"),
                    solve_completed_at=solved_at,
                    submit_reason_digest=outcomes.get("submit_reason_digest"),
                    approval=row,
                    approver_actor=accounts.get("approver"),
                )
                and _nonempty_str(captures.get("solve_workflow_audit_id"))
                and netplan_draft_admissible(pre_state, records.get("rebalance_store_id"))
                and post_state.get("options_by_entity") == pre_state.get("options_by_entity")
                and netplan_disclosure_ready(pre_payload, records, scope.get("tenant_id"))
                and netplan_disclosure_ready(
                    post_payload,
                    records,
                    scope.get("tenant_id"),
                    require_selected_candidate=True,
                )
                and isinstance(captures.get("solve_solver_status"), str)
                and captures["solve_solver_status"] in NETPLAN_FEASIBLE_SOLVER_STATUSES
                and captures.get("solve_is_stale") is False
                and captures.get("solve_is_infeasible") is False
                and _nonempty_str(captures.get("scenario_model_version"))
                and _nonempty_str(captures.get("scenario_feature_version"))
                and _nonempty_str(captures.get("scenario_solver_version"))
                and captures.get("solve_solver_version") == NETPLAN_PRODUCTION_SOLVER_VERSION
                and captures.get("solve_execution_mode") == NETPLAN_PRODUCTION_EXECUTION_MODE
                and captures.get("solve_authoritative_contract_version") == NETPLAN_PRODUCTION_SOLVER_VERSION
                and isinstance(captures.get("solve_authoritative_status"), str)
                and captures["solve_authoritative_status"] == captures.get("solve_solver_status")
                and captures["solve_authoritative_status"] in NETPLAN_FEASIBLE_SOLVER_STATUSES
                and captures.get("solve_model_version") == captures.get("scenario_model_version")
                and captures.get("solve_feature_version") == captures.get("scenario_feature_version")
                and pre_state.get("model_version") == post_state.get("model_version") == captures.get("scenario_model_version")
                and pre_state.get("feature_version") == post_state.get("feature_version") == captures.get("scenario_feature_version")
                and pre_state.get("solver_version") == post_state.get("solver_version") == captures.get("scenario_solver_version")
                and pre_state.get("solve.model_version") == post_state.get("solve.model_version") == captures.get("scenario_model_version")
                and pre_state.get("solve.scenario_id") == post_state.get("solve.scenario_id") == records.get("scenario_id")
                and _netplan_solve_result_and_engine_ok(
                    post_solve,
                    expected_solver_status=captures.get("solve_solver_status"),
                    expected_solver_version=captures.get("solve_solver_version"),
                    expected_model_version=captures.get("scenario_model_version"),
                    expected_feature_version=captures.get("scenario_feature_version"),
                    expected_modelled_classes=cap_modelled,
                    expected_unmodelled_classes=cap_unmodelled,
                    expected_execution_mode=captures.get("solve_execution_mode"),
                    expected_authoritative_contract_version=captures.get(
                        "solve_authoritative_contract_version"
                    ),
                    expected_authoritative_status=captures.get("solve_authoritative_status"),
                )
                and _netplan_solve_timestamp_fresh(
                    solved_at,
                    before_solved_at=pre_state.get("solve.solved_at"),
                    previous_completed_at=captures.get("previous_solve_completed_at"),
                )
                and post_state.get("solve.solved_at") == solved_at
                and cap_modelled is not None
                and post_modelled is not None
                and cap_unmodelled is not None
                and post_unmodelled is not None
                and cap_modelled == post_modelled == row.get("modelled_constraint_classes")
                and cap_unmodelled == post_unmodelled == row.get("unmodelled_constraint_classes")
                and records.get("modelled_class") in post_modelled
                and records.get("unmodelled_class") in post_unmodelled
                and all(pre_proof.get(key) == post_proof.get(key) for key in ("solver_problem_hash", "selected_candidate_id", "policy_version_id", "requires_acknowledgement", "acknowledgement_id"))
                and row.get("solver_problem_hash") == post_proof.get("solver_problem_hash")
                and row.get("selected_candidate_id") == post_proof.get("selected_candidate_id")
                and row.get("disclosure_policy_version_id") == post_proof.get("policy_version_id")
                and (not post_proof.get("requires_acknowledgement") or row.get("disclosure_acknowledgement_id") == post_proof.get("acknowledgement_id"))
                and post_state.get("status") == "approved"
            )
            bound = (
                prerequisite_bound
                and _same_json(row, captures.get("decide_approval_record"))
                and netplan_approval_record_valid(
                    row,
                    scenario_id=records.get("scenario_id"),
                    approver=accounts.get("approver"),
                    approval_ref=scope.get("approval_ref"),
                    expected_reason_digest=outcomes.get("approval_reason_digest"),
                    modelled_classes=cap_modelled,
                    unmodelled_classes=cap_unmodelled,
                    disclosure=post_proof,
                )
                and _canonical_uuid(accounts.get("approver")) is not None
                and accounts.get("approver") != accounts.get("primary")
                and row.get("actor_id") == row.get("approval_principal_id") == accounts.get("approver")
                and _present(scope.get("approval_ref"))
                and row.get("approval_receipt_id") == scope.get("approval_ref") == actor.get("approval_ref")
                and row.get("scenario_id") == records.get("scenario_id")
                and row.get("decision") == "approved"
                and row.get("authentic_approval_verified") is True
                and isinstance(row.get("modelled_constraint_classes"), list)
                and records.get("modelled_class") in row["modelled_constraint_classes"]
                and isinstance(row.get("unmodelled_constraint_classes"), list)
                and records.get("unmodelled_class") in row["unmodelled_constraint_classes"]
                and _present(row.get("decided_at")) and _present(row.get("reason"))
                and bool(DIGEST_PATTERN.fullmatch(str(outcomes.get("submit_reason_digest") or "")))
                and bool(DIGEST_PATTERN.fullmatch(str(outcomes.get("approval_reason_digest") or "")))
                and outcome_content_digest({"reason": row.get("reason")}) == outcomes.get("approval_reason_digest")
            )
        else:
            pre_state, post_state = _as_dict(before.get("state")), _as_dict(after.get("state"))
            bound = (
                _canonical_uuid(accounts.get("primary")) is not None
                and pre_state.get("meta.scope.storeId") == post_state.get("meta.scope.storeId") == records.get("store_id")
                and pre_state.get("meta.scope.subjectId") == post_state.get("meta.scope.subjectId") == accounts.get("primary")
                and _franchise_reports_in_scope(
                    before_rows,
                    store_id=records.get("store_id"),
                    subject_id=accounts.get("primary"),
                )
                and _franchise_reports_in_scope(
                    after_rows,
                    store_id=records.get("store_id"),
                    subject_id=accounts.get("primary"),
                )
                and row.get("subjectId") == accounts.get("primary")
                and row.get("storeId") == records.get("store_id")
                and row.get("status") == "received"
                and _present(row.get("createdAt"))
                and _present(row.get("category")) and isinstance(row.get("message"), str) and bool(row["message"].strip())
                and _present(row.get("correlationId"))
                and row.get("correlationId") == _as_dict(entry.get("correlation_ids")).get("report")
                and outcome_content_digest({key: row.get(key) for key in ("category", "message")}) == outcomes.get("report_content_digest")
                and bool(DIGEST_PATTERN.fullmatch(str(outcomes.get("report_reason_digest") or "")))
                and outcome_content_digest({"reason": row["message"].strip()}) == outcomes.get("report_reason_digest")
            )
        if not fresh or not bound:
            problems.append("fresh named approval binding missing" if approval else "durable written franchise report binding missing")
    write_correlations = [correlation_ids.get(step.name) for step in spec.writes]
    if not all(_nonempty_str(value) for value in write_correlations) or len(
        set(write_correlations)
    ) != len(spec.writes):
        problems.append("write correlation ids missing or reused")
    binding_writes: dict[str, dict[str, Any]] = {
        key: {"action": action} for key, action in authorized_actions.items()
    }
    if spec.journey_id == "franchise":
        # The row's content was bound to the authorized digest above.
        report_rows = _as_dict(after.get("state")).get("reports")
        for row in report_rows if isinstance(report_rows, list) else []:
            if isinstance(row, dict) and row.get("reportId") == captures.get("report_id"):
                binding_writes.setdefault("report", {}).update(
                    category=row.get("category"), message=row.get("message")
                )
    binding_variables = {
        "record": records,
        "account": scope_account_ids,
        "write": binding_writes,
        "captured": captures,
        "governance": _as_dict(outcomes.get("governance")),
        "governance_export": _as_dict(outcomes.get("governance_export")),
        "correlation": correlation_ids,
        "approval_ref": scope_approval_ref,
        "tenant_id": scope_tenant,
    }
    write_readbacks = _as_dict(entry.get("write_readbacks"))
    for step in spec.writes:
        if spec.journey_id == "governance" and step.name == "export_evidence_package":
            continue  # validated above against GOVERNANCE_EXPORT_POST_CONTRACT
        problems.extend(
            _served_binding_problems(
                step.name,
                write_readbacks.get(step.name),
                step.response_bindings,
                binding_variables,
            )
        )
    missing_audit: list[str] = []
    audit_steps = list(spec.writes) + ([spec.policy.submit] if spec.policy is not None else [])
    for step in audit_steps:
        expected = expected_audit_binding(
            spec,
            step,
            scope,
            captures,
            correlation_ids,
            policy_outcome=entry.get("policy_outcome"),
            write_readbacks=write_readbacks,
        )
        if not any(
            ref.get("write") == step.name
            and audit_ref_matches_binding(ref, expected)
            and decision_authorizes(
                ref.get("authorization_action"),
                ref.get("authorization_resource"),
                expected_authorization(step, authorized_actions.get(step.name)),
            )
            for ref in audit_refs
        ):
            missing_audit.append(step.name)
    if missing_audit:
        problems.append(f"audit refs missing for {missing_audit}")
    if not isinstance(raw_audit_refs, list) or sorted(
        str(_as_dict(ref).get("write")) for ref in raw_audit_refs
    ) != sorted(step.name for step in audit_steps):
        problems.append("audit refs must be exactly one per write")
    raw_job_refs = entry.get("job_refs")
    job_refs = raw_job_refs if isinstance(raw_job_refs, list) else []
    if not isinstance(raw_job_refs, list) or len(raw_job_refs) != (spec.job is not None):
        problems.append("job refs must be exactly one per declared job")
    if spec.job is not None:
        expected_job_id = captures.get(spec.job.id_capture)
        expected_result_id = (
            captures.get("adlift_report_id") if spec.journey_id == "growth" else None
        )
        expected_prev_id = (
            captures.get(spec.job.previous_result_capture)
            if spec.job.previous_result_capture
            else None
        )
        authorized_campaign = (
            _as_dict(outcomes.get("adlift_campaign")) if spec.journey_id == "growth" else {}
        )
        auth_snapshots = (
            _nonempty_string_list(authorized_campaign.get("source_snapshot_ids"))
            if spec.journey_id == "growth"
            else None
        )
        auth_treatment = (
            _nonempty_string_list(authorized_campaign.get("treatment_store_ids"))
            if spec.journey_id == "growth"
            else None
        )
        auth_controls = (
            _nonempty_string_list(authorized_campaign.get("candidate_control_store_ids"))
            if spec.journey_id == "growth"
            else None
        )
        expected_prev_version = (
            captures.get("previous_report_version") if spec.journey_id == "growth" else None
        )
        prev_treatment = (
            _nonempty_string_list(captures.get("previous_treatment_store_ids"))
            if spec.journey_id == "growth"
            else None
        )
        prev_controls = (
            _nonempty_string_list(captures.get("previous_control_store_ids"))
            if spec.journey_id == "growth"
            else None
        )
        auth_pre_start = _parse_iso_date(authorized_campaign.get("pre_period_start"))
        auth_pre_end = _parse_iso_date(authorized_campaign.get("pre_period_end"))
        auth_camp_start = _parse_iso_date(authorized_campaign.get("campaign_period_start"))
        auth_camp_end = _parse_iso_date(authorized_campaign.get("campaign_period_end"))
        auth_obs_count = authorized_campaign.get("observation_count")
        growth_scope_ok = spec.journey_id != "growth" or (
            authorized_campaign.get("campaign_id") == records.get("campaign_id")
            and type(authorized_campaign.get("campaign_configuration_revision")) is int
            and authorized_campaign["campaign_configuration_revision"] >= 1
            and _nonempty_str(authorized_campaign.get("declared_data_version"))
            and auth_snapshots is not None
            and auth_treatment is not None
            and prev_treatment is not None
            and prev_treatment == auth_treatment
            and auth_controls is not None
            and prev_controls is not None
            and set(prev_controls) <= set(auth_controls)
            and auth_pre_start is not None
            and auth_pre_end is not None
            and auth_camp_start is not None
            and auth_camp_end is not None
            and auth_pre_start <= auth_pre_end < auth_camp_start <= auth_camp_end
            and type(auth_obs_count) is int
            and auth_obs_count >= 1
            and type(expected_prev_version) is int
            and expected_prev_version >= 1
        )
        def _growth_job_ref_ok(ref: Mapping[str, Any]) -> bool:
            if spec.journey_id != "growth":
                return True
            ref_snapshots = _nonempty_string_list(ref.get("source_snapshot_ids"))
            ref_treatment = _nonempty_string_list(ref.get("treatment_store_ids"))
            ref_controls = _nonempty_string_list(ref.get("control_store_ids"))
            ref_card_treatment = _nonempty_string_list(ref.get("report_card_treatment_stores"))
            ref_card_controls = _nonempty_string_list(ref.get("report_card_control_stores"))
            raw_ref_matches = ref.get("matched_controls")
            ref_matches_ok = (
                isinstance(raw_ref_matches, list)
                and bool(raw_ref_matches)
                and all(
                    isinstance(item, dict)
                    and set(item) == {"treatment_store_id", "control_store_id"}
                    and _nonempty_str(item.get("treatment_store_id"))
                    and _nonempty_str(item.get("control_store_id"))
                    and item["treatment_store_id"].strip() == item["treatment_store_id"]
                    and item["control_store_id"].strip() == item["control_store_id"]
                    for item in raw_ref_matches
                )
                and ref_treatment is not None
                and ref_controls is not None
                and all(item["treatment_store_id"] in set(ref_treatment) for item in raw_ref_matches)
                and [item["control_store_id"] for item in raw_ref_matches] == ref_controls
            )
            job_prov = _as_dict(ref.get("job_report_provenance"))
            job_prov_snapshots = _nonempty_string_list(job_prov.get("source_snapshot_ids"))
            # The recorded branch decides what is due, never the fields left over.
            post_status = ref.get("post_status")
            post_ok = (
                isinstance(post_status, str)
                and post_status in ADLIFT_POST_MODES
                and ref.get("post_mode") == ADLIFT_POST_MODES[post_status]
            )
            if ref.get("post_mode") == ADLIFT_POST_SYNCHRONOUS:
                post_ok = (
                    post_ok
                    and _same_json(ref.get("post_report_count"), 1)
                    and ref.get("post_report_campaign_ids") == [records.get("campaign_id")]
                    and _same_json(ref.get("post_report_provenance"), job_prov)
                )
            else:
                post_ok = post_ok and not any(key in ref for key in ADLIFT_POST_REPORT_FIELDS)
            return (
                _same_json(ref.get("job_report_count"), 1)
                and ref.get("job_report_campaign_ids") == [records.get("campaign_id")]
                and type(ref.get("previous_report_version")) is int
                and ref["previous_report_version"] == expected_prev_version
                and type(ref.get("report_version")) is int
                and ref["report_version"] >= 1
                and ref["report_version"] > ref["previous_report_version"]
                and bool(DIGEST_PATTERN.fullmatch(str(ref.get("report_sha256") or "")))
                and ref.get("campaign_id") == records.get("campaign_id")
                and ref.get("model_version") == ADLIFT_MODEL_VERSION
                and ref.get("feature_version") == ADLIFT_FEATURE_VERSION
                and ref.get("estimator_execution_mode") == ADLIFT_PRODUCTION_EXECUTION_MODE
                and ref.get("estimator_library") == ADLIFT_PRODUCTION_LIBRARY
                and _nonempty_str(ref.get("estimator_library_version"))
                and ref.get("estimator_model_version") == ADLIFT_MODEL_VERSION == ref.get("model_version")
                and _nonempty_str(ref.get("generated_at"))
                and ref_snapshots is not None
                and auth_snapshots is not None
                and sorted(set(ref_snapshots)) == sorted(set(auth_snapshots))
                and ref_treatment is not None
                and auth_treatment is not None
                and ref_treatment == auth_treatment
                and ref_controls is not None
                and auth_controls is not None
                and set(ref_controls) <= set(auth_controls)
                and ref_card_treatment == ref_treatment
                and ref_card_controls == ref_controls
                and ref_matches_ok
                and _same_json(
                    ref.get("campaign_configuration_revision"),
                    authorized_campaign.get("campaign_configuration_revision"),
                )
                and ref.get("declared_data_version")
                == authorized_campaign.get("declared_data_version")
                and job_prov.get("report_id") == ref.get("result_id")
                and job_prov.get("report_version") == ref.get("report_version")
                and job_prov.get("report_sha256") == ref.get("report_sha256")
                and job_prov.get("campaign_id") == ref.get("campaign_id")
                and job_prov.get("model_version") == ref.get("model_version")
                and job_prov.get("feature_version") == ref.get("feature_version")
                and job_prov.get("estimator_execution_mode") == ref.get("estimator_execution_mode")
                and job_prov.get("estimator_library") == ref.get("estimator_library")
                and job_prov.get("estimator_library_version") == ref.get("estimator_library_version")
                and job_prov.get("estimator_model_version") == ref.get("estimator_model_version")
                and job_prov.get("generated_at") == ref.get("generated_at")
                and job_prov_snapshots == ref_snapshots
                and job_prov.get("treatment_store_ids") == ref_treatment
                and job_prov.get("control_store_ids") == ref_controls
                and job_prov.get("matched_controls") == raw_ref_matches
                and job_prov.get("report_card_treatment_stores") == ref_card_treatment
                and job_prov.get("report_card_control_stores") == ref_card_controls
                and post_ok
            )

        if not (
            growth_scope_ok
            and _nonempty_str(expected_job_id)
            and (spec.journey_id != "growth" or _nonempty_str(expected_result_id))
            and (not spec.job.previous_result_capture or _nonempty_str(expected_prev_id))
            and any(
                isinstance(ref, dict)
                and ref.get("status") == "succeeded"
                and _nonempty_str(ref.get("job_id"))
                and ref.get("job_id") == expected_job_id
                and not _served_binding_problems(
                    "job", ref.get("readback"), spec.job.result_bindings, binding_variables
                )
                and not _served_binding_problems(
                    "job result",
                    ref.get("result_readback"),
                    spec.job.result_read_bindings,
                    binding_variables,
                )
                and _nonempty_str(ref.get("result_id"))
                and (spec.journey_id != "growth" or ref.get("result_id") == expected_result_id)
                and (
                    not spec.job.previous_result_capture
                    or (
                        _nonempty_str(ref.get("previous_result_id"))
                        and ref.get("previous_result_id") == expected_prev_id
                    )
                )
                and ref.get("result_id") != ref.get("previous_result_id")
                and _growth_job_ref_ok(ref)
                for ref in job_refs
            )
        ):
            problems.append("durable job reference missing or not succeeded")
    raw_ui_rows = entry.get("ui_checks")
    ui_rows = raw_ui_rows if isinstance(raw_ui_rows, list) else []
    # A failed check ends the run, so a second row for it was never recorded.
    if not isinstance(raw_ui_rows, list) or sorted(
        str(_as_dict(row).get("name")) for row in ui_rows
    ) != sorted(check.name for check in spec.ui_checks):
        problems.append("live UI checks must be exactly one per declared check")
    for check in spec.ui_checks:
        captures = _as_dict(entry.get("captured"))
        fresh_solve = spec.journey_id != "expansion" or _nonempty_str(
            captures.get("solve_completed_at")
        )
        if not fresh_solve:
            problems.append("fresh solve timestamp missing")
        variables = {"record": records, "captured": captures}
        expected_url: str | None = None
        expected_steps: list[dict[str, str]] = []
        if fresh_solve and all(key in records for key in spec.required_records):
            try:
                expected_url = render(check.url, variables, quote=True)
                expected_steps = [
                    {
                        "action": step.action,
                        "selector": render(step.selector, variables, quote=False),
                        "text": render(step.text, variables, quote=False) if step.text else "",
                    }
                    for step in check.steps
                ]
            except KeyError:
                expected_url = None
                expected_steps = []
        expected_subject = scope_actors.get(check.actor)
        if not any(
            isinstance(row, dict)
            and check.actor in spec.granted_actors
            and row.get("name") == check.name
            and row.get("after_write") == check.after_write
            and row.get("actor") == check.actor
            and _nonempty_str(expected_subject)
            and subjects.get(check.actor) == expected_subject
            and row.get("subject") == expected_subject
            and _nonempty_str(expected_url)
            and row.get("url") == expected_url
            and row.get("program") == LIVE_UI_PROGRAM
            and row.get("status") == STATUS_PASSED
            and type(row.get("exit_code")) is int
            and row.get("exit_code") == 0
            and row.get("command") == list(LIVE_UI_COMMAND)
            and bool(expected_steps)
            and row.get("steps") == expected_steps
            for row in ui_rows
        ):
            problems.append(f"live UI check missing for {check.name}")
    grants = _as_dict(actor.get("verified_grants"))
    if "denied" in grants:
        problems.append("denied actor unexpectedly holds a served grant")
    for slot in spec.granted_actors:
        grant = _as_dict(grants.get(slot))
        expected_slot_tenant = _slot_expected_tenant(scope_tenant, scope_foreign_tenant, slot)
        if (
            not _nonempty_str(grant.get("event_id"))
            or not _nonempty_str(grant.get("correlation_id"))
            or grant.get("outcome") != "allow"
            or expected_slot_tenant is None
            or grant.get("tenant_id") != expected_slot_tenant
            or _canonical_uuid(grant.get("account_ref")) is None
            or _canonical_uuid(grant.get("account_ref")) != scope_account_ids.get(slot)
            or not decision_authorizes(
                grant.get("action"),
                grant.get("resource"),
                expected_authorization(grant_step(spec, slot)),
            )
        ):
            problems.append(f"served business grant missing for {slot}")
    if "approver" in spec.granted_actors:
        read_view = _as_dict(captures.get("approver_read"))
        readback_view = _as_dict(captures.get("approver_readback"))
        for stage, step, view, served_identity, served in (
            ("read", spec.read, read_view, entry.get("before"), grants.get("approver")),
            ("readback", spec.readback, readback_view, entry.get("after"),
             readback_view.get("served_decision")),
        ):
            decision = _as_dict(served)
            if (
                not served_identity
                or not _same_json(view.get("identity"), served_identity)
                or scope_tenant is None
                or view.get("tenant_id") != scope_tenant
                or not _nonempty_str(view.get("correlation_id"))
                or decision.get("correlation_id") != view["correlation_id"]
                or not _nonempty_str(decision.get("event_id"))
                or decision.get("outcome") != "allow"
                or decision.get("tenant_id") != scope_tenant
                or scope_account_ids.get("approver") is None
                or decision.get("account_ref") != scope_account_ids["approver"]
                or not decision_authorizes(
                    decision.get("action"), decision.get("resource"), expected_authorization(step)
                )
            ):
                problems.append(f"approver's own {stage} of the record missing or different")
    if not identities_distinct(audit_identities(entry)):
        problems.append("one audit event or correlation stands for two requests")
    probes = _as_dict(entry.get("negative_probes"))
    for probe in ("cross_tenant_denied", "wrong_role_denied"):
        if probes.get(probe) is not True:
            problems.append(f"negative probe {probe} not proven")
    if spec.journey_id == "governance":
        if probes.get("decision_role_export_denied") is not True:
            problems.append("negative probe decision_role_export_denied not proven")
        if probes.get("cross_tenant_export_denied") is not True:
            problems.append("negative probe cross_tenant_export_denied not proven")
        exporter_read = _as_dict(captures.get("exporter_read"))
        foreign_exporter_read = _as_dict(captures.get("foreign_exporter_read"))
        before_exports = exporter_read.get("exports")
        before_foreign_exports = foreign_exporter_read.get("exports")
        before_op_packages = exporter_read.get("operator_packages")
        before_foreign_op_packages = foreign_exporter_read.get("operator_packages")
        expected_source_digest = exporter_read.get("source_digest")
        expected_foreign_source_digest = foreign_exporter_read.get("source_digest")
        before_home_retained_count = exporter_read.get("tenant_retained_count")
        before_home_retained_digest = exporter_read.get("tenant_retained_digest")
        before_foreign_retained_count = foreign_exporter_read.get("tenant_retained_count")
        before_foreign_retained_digest = foreign_exporter_read.get("tenant_retained_digest")
        foreign_decision_id = _as_dict(scope.get("foreign_records")).get("evidence_decision_id")
        write_corr_set = {value for value in write_correlations if _nonempty_str(value)}
        refusal_decision = _as_dict(captures.get("decision_role_export_denied"))
        decision_exports = refusal_decision.get("exporter_exports")
        decision_op_packages = refusal_decision.get("exporter_operator_packages")
        gate_decision_canon = evaluate_governance_export_history(
            decision_exports,
            operator_format=False,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
            ],
            status=refusal_decision.get("exporter_exports_status"),
            recorded_count=refusal_decision.get("exporter_exports_count"),
            require_recorded_count=True,
            baseline_rows=before_exports,
            prev_same_format_rows=before_exports,
            prev_sequence_rows=before_op_packages,
            prev_sequence_operator=True,
            default_dependency="authorization",
            label="gate_decision_refusal_home_canonical",
        )
        gate_decision_op = evaluate_governance_export_history(
            decision_op_packages,
            operator_format=True,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=exporter_account,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
            ],
            status=refusal_decision.get("exporter_operator_packages_status"),
            recorded_count=refusal_decision.get("exporter_operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=refusal_decision.get(
                "exporter_operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            baseline_rows=before_op_packages,
            prev_same_format_rows=before_op_packages,
            prev_sequence_rows=decision_exports,
            prev_sequence_operator=False,
            default_dependency="authorization",
            label="gate_decision_refusal_home_operator",
        )
        decision_refusal_ok = (
            isinstance(refusal_decision.get("canonical"), dict)
            and isinstance(refusal_decision.get("legacy"), dict)
            and gate_decision_canon.ok
            and gate_decision_op.ok
            and _nonempty_str(expected_source_digest)
            and refusal_decision.get("source_digest") == expected_source_digest
            and type(before_home_retained_count) is int
            and before_home_retained_count >= 0
            and isinstance(before_home_retained_digest, str)
            and bool(HEX64_PATTERN.fullmatch(before_home_retained_digest))
        )
        for kind, corr_key in (
            ("canonical", "decision_role_export_denied_canonical"),
            ("legacy", "decision_role_export_denied_legacy"),
        ):
            proof = _as_dict(refusal_decision.get(kind))
            proof_ledger = _as_dict(proof.get("ledger"))
            proof_foreign_audit = _as_dict(proof.get("foreign_audit"))
            corr_val = correlation_ids.get(corr_key)
            decision_refusal_ok = decision_refusal_ok and (
                _nonempty_str(corr_val)
                and corr_val not in write_corr_set
                and proof.get("correlation_id") == corr_val
                and proof.get("status") in DENIED_STATUSES
                and _nonempty_str(proof.get("authorization_event_id"))
                and proof.get("authorization_outcome") == "deny"
                and decision_authorizes(
                    proof.get("authorization_action"),
                    proof.get("authorization_resource"),
                    ("export", "audit"),
                )
                and scope_account_ids.get("primary") is not None
                and proof.get("actor") == scope_account_ids["primary"]
                and scope_tenant is not None
                and proof.get("tenant_id") == scope_tenant
                and type(proof.get("export_audit_event_count")) is int
                and proof.get("export_audit_event_count") == 0
                and proof_ledger.get("status") == 200
                and proof_ledger.get("tenant_id") == scope_tenant
                and proof_ledger.get("correlation_id") == corr_val
                and type(proof_ledger.get("correlation_match_count")) is int
                and proof_ledger.get("correlation_match_count") == 0
                and proof_ledger.get("correlation_export_ids") == []
                and type(proof_ledger.get("tenant_retained_count")) is int
                and proof_ledger.get("tenant_retained_count") == before_home_retained_count
                and proof_ledger.get("tenant_retained_digest") == before_home_retained_digest
                and _ledger_observer_coverage_complete(proof_ledger.get("observer_coverage"))
                and proof_foreign_audit.get("status") == 200
                and scope_foreign_tenant is not None
                and proof_foreign_audit.get("tenant_id") == scope_foreign_tenant
                and proof_foreign_audit.get("correlation_id") == corr_val
                and type(proof_foreign_audit.get("export_audit_event_count")) is int
                and proof_foreign_audit.get("export_audit_event_count") == 0
                and type(proof_foreign_audit.get("foreign_allow_event_count")) is int
                and proof_foreign_audit.get("foreign_allow_event_count") == 0
            )
        if not decision_refusal_ok:
            problems.append("decision role export refusal audit/source proof missing or invalid")
        cross_proof = _as_dict(captures.get("cross_tenant_export_denied"))
        cross_exports = cross_proof.get("exporter_exports")
        cross_op_packages = cross_proof.get("exporter_operator_packages")
        cross_foreign_exports = cross_proof.get("foreign_exports")
        cross_foreign_op_packages = cross_proof.get("foreign_operator_packages")
        cross_corr_val = correlation_ids.get("cross_tenant_export_denied")
        cross_home_ledger = _as_dict(cross_proof.get("home_ledger"))
        cross_foreign_audit = _as_dict(cross_proof.get("foreign_audit"))
        cross_foreign_ledger = _as_dict(cross_proof.get("foreign_ledger"))
        cross_fp_start = _parse_iso_datetime(foreign_exporter_read.get("period_start"))
        cross_fp_end = _parse_iso_datetime(foreign_exporter_read.get("period_end"))
        cross_date_from = cross_proof.get("date_from")
        cross_date_to = cross_proof.get("date_to")
        cross_from_bound = (
            _parse_governance_window_bound(cross_date_from, end_of_day=False)
            if _nonempty_str(cross_date_from) and cross_date_from == cross_date_from.strip()
            else None
        )
        cross_to_bound = (
            _parse_governance_window_bound(cross_date_to, end_of_day=True)
            if _nonempty_str(cross_date_to) and cross_date_to == cross_date_to.strip()
            else None
        )
        home_decision_id = records.get("evidence_decision_id")
        gate_cross_home_canon = evaluate_governance_export_history(
            cross_exports,
            operator_format=False,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
                (cross_foreign_exports, False),
                (cross_foreign_op_packages, True),
            ],
            status=cross_proof.get("exporter_exports_status"),
            recorded_count=cross_proof.get("exporter_exports_count"),
            require_recorded_count=True,
            baseline_rows=before_exports,
            prev_same_format_rows=decision_exports,
            prev_sequence_rows=decision_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="gate_cross_refusal_home_canonical",
        )
        gate_cross_home_op = evaluate_governance_export_history(
            cross_op_packages,
            operator_format=True,
            tenant_id=scope_tenant,
            forbidden_decision_id=foreign_decision_id,
            expected_actor=exporter_account,
            opposite_tenant_histories=[
                (before_foreign_exports, False),
                (before_foreign_op_packages, True),
                (cross_foreign_exports, False),
                (cross_foreign_op_packages, True),
            ],
            status=cross_proof.get("exporter_operator_packages_status"),
            recorded_count=cross_proof.get("exporter_operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=cross_proof.get(
                "exporter_operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            baseline_rows=before_op_packages,
            prev_same_format_rows=decision_op_packages,
            prev_sequence_rows=cross_exports,
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="gate_cross_refusal_home_operator",
        )
        gate_cross_foreign_canon = evaluate_governance_export_history(
            cross_foreign_exports,
            operator_format=False,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=home_decision_id,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (decision_exports, False),
                (decision_op_packages, True),
                (cross_exports, False),
                (cross_op_packages, True),
            ],
            status=cross_proof.get("foreign_exports_status"),
            recorded_count=cross_proof.get("foreign_exports_count"),
            require_recorded_count=True,
            baseline_rows=before_foreign_exports,
            prev_same_format_rows=before_foreign_exports,
            prev_sequence_rows=before_foreign_op_packages,
            prev_sequence_operator=True,
            default_dependency="tenant-isolation",
            label="gate_cross_refusal_foreign_canonical",
        )
        gate_cross_foreign_op = evaluate_governance_export_history(
            cross_foreign_op_packages,
            operator_format=True,
            tenant_id=scope_foreign_tenant,
            forbidden_decision_id=home_decision_id,
            expected_actor=foreign_exporter_account,
            opposite_tenant_histories=[
                (before_exports, False),
                (before_op_packages, True),
                (decision_exports, False),
                (decision_op_packages, True),
                (cross_exports, False),
                (cross_op_packages, True),
            ],
            status=cross_proof.get("foreign_operator_packages_status"),
            recorded_count=cross_proof.get("foreign_operator_packages_count"),
            require_recorded_count=True,
            recorded_correlation_id=cross_proof.get(
                "foreign_operator_packages_correlation_id"
            ),
            require_recorded_correlation_id=True,
            baseline_rows=before_foreign_op_packages,
            prev_same_format_rows=before_foreign_op_packages,
            prev_sequence_rows=cross_foreign_exports,
            prev_sequence_operator=False,
            default_dependency="tenant-isolation",
            label="gate_cross_refusal_foreign_operator",
        )
        cross_refusal_ok = (
            _nonempty_str(cross_corr_val)
            and cross_corr_val not in write_corr_set
            and cross_proof.get("correlation_id") == cross_corr_val
            and cross_proof.get("status") in CROSS_TENANT_EXPORT_REFUSALS
            and _nonempty_str(foreign_decision_id)
            and cross_proof.get("decision_id") == foreign_decision_id
            and type(foreign_exporter_read.get("decision_version")) is int
            and foreign_exporter_read["decision_version"] >= 1
            and type(cross_proof.get("expected_decision_version")) is int
            and cross_proof.get("expected_decision_version")
            == foreign_exporter_read.get("decision_version")
            and cross_proof.get("has_expected_document_sha256") is False
            and cross_fp_start is not None
            and cross_fp_end is not None
            and cross_from_bound is not None
            and cross_to_bound is not None
            and cross_from_bound <= cross_fp_start <= cross_fp_end <= cross_to_bound
            and _nonempty_str(cross_proof.get("authorization_event_id"))
            and cross_proof.get("authorization_outcome") in {"allow", "deny"}
            and decision_authorizes(
                cross_proof.get("authorization_action"),
                cross_proof.get("authorization_resource"),
                ("export", "audit"),
            )
            and scope_account_ids.get("exporter") is not None
            and cross_proof.get("actor") == scope_account_ids["exporter"]
            and scope_tenant is not None
            and cross_proof.get("tenant_id") == scope_tenant
            and type(cross_proof.get("export_audit_event_count")) is int
            and cross_proof.get("export_audit_event_count") == 0
            and gate_cross_home_canon.ok
            and gate_cross_home_op.ok
            and gate_cross_foreign_canon.ok
            and gate_cross_foreign_op.ok
            and _nonempty_str(expected_source_digest)
            and cross_proof.get("source_digest") == expected_source_digest
            and cross_home_ledger.get("status") == 200
            and cross_home_ledger.get("tenant_id") == scope_tenant
            and cross_home_ledger.get("correlation_id") == cross_corr_val
            and type(cross_home_ledger.get("correlation_match_count")) is int
            and cross_home_ledger.get("correlation_match_count") == 0
            and cross_home_ledger.get("correlation_export_ids") == []
            and type(before_home_retained_count) is int
            and type(cross_home_ledger.get("tenant_retained_count")) is int
            and cross_home_ledger.get("tenant_retained_count") == before_home_retained_count
            and cross_home_ledger.get("tenant_retained_digest") == before_home_retained_digest
            and _ledger_observer_coverage_complete(cross_home_ledger.get("observer_coverage"))
            and cross_foreign_audit.get("status") == 200
            and scope_foreign_tenant is not None
            and cross_foreign_audit.get("tenant_id") == scope_foreign_tenant
            and cross_foreign_audit.get("correlation_id") == cross_corr_val
            and type(cross_foreign_audit.get("export_audit_event_count")) is int
            and cross_foreign_audit.get("export_audit_event_count") == 0
            and type(cross_foreign_audit.get("foreign_allow_event_count")) is int
            and cross_foreign_audit.get("foreign_allow_event_count") == 0
            and cross_foreign_ledger.get("status") == 200
            and cross_foreign_ledger.get("tenant_id") == scope_foreign_tenant
            and cross_foreign_ledger.get("correlation_id") == cross_corr_val
            and type(cross_foreign_ledger.get("correlation_match_count")) is int
            and cross_foreign_ledger.get("correlation_match_count") == 0
            and cross_foreign_ledger.get("correlation_export_ids") == []
            and type(before_foreign_retained_count) is int
            and type(cross_foreign_ledger.get("tenant_retained_count")) is int
            and cross_foreign_ledger.get("tenant_retained_count") == before_foreign_retained_count
            and cross_foreign_ledger.get("tenant_retained_digest") == before_foreign_retained_digest
            and _ledger_observer_coverage_complete(cross_foreign_ledger.get("observer_coverage"))
            and _nonempty_str(expected_foreign_source_digest)
            and cross_proof.get("foreign_source_digest") == expected_foreign_source_digest
        )
        if not cross_refusal_ok:
            problems.append("cross-tenant export refusal audit/source proof missing or invalid")
    if spec.policy is not None:
        # Recheck the saved, non-payload proof at the receipt trust boundary;
        # a resealed boolean or legacy fresh refusal is not policy evidence.
        policy = _as_dict(entry.get("policy_outcome"))
        submitted = _as_dict(policy.get("submission"))
        authorized = _as_dict(outcomes.get("policy_probe"))
        history, evidence = _as_dict(policy.get("history")), _as_dict(policy.get("evidence"))
        trail = policy.get("transitions")
        trail = trail if isinstance(trail, list) and all(isinstance(item, dict) for item in trail) else []
        policy_corr = policy.get("correlation_id")
        write_corr_set = {value for value in write_correlations if _nonempty_str(value)}
        policy_proven = (
            probes.get("policy_rejected") is True
            and policy.get("idempotency_replayed") is False
            and not policy.get("replayed")
            and not replayed_write_markers(submitted)
            and policy.get("status") == 201 and policy.get("readback_status") == 200
            and policy.get("mode") == "quarantined" and policy.get("durable") is True
            and _nonempty_str(policy_corr)
            and submitted.get("processing_state") == "SUBMITTED" and submitted.get("intake_method") == "URL"
            and type(submitted.get("version")) is int and submitted["version"] == 1
            and all(_canonical_uuid(submitted.get(key)) for key in (
                "intake_id", "transition_id", "audit_event_id", "outbox_event_id", "correlation_id"))
            and policy.get("record_id") == submitted.get("intake_id")
            and policy.get("tenant_id") == scope.get("tenant_id")
            and policy.get("submitter_subject_id") == _as_dict(scope.get("account_ids")).get("primary")
            and isinstance(authorized.get("scope"), dict)
            and set(authorized["scope"]) == {"brand_id", "region_id", "assigned_area_id", "heat_zone_id"}
            and all(value is None or _canonical_uuid(value) for value in authorized["scope"].values())
            and policy.get("scope") == authorized["scope"]
            and bool(DIGEST_PATTERN.fullmatch(str(authorized.get("submission_body_digest") or "")))
            and bool(DIGEST_PATTERN.fullmatch(str(authorized.get("original_url_digest") or "")))
            and bool(DIGEST_PATTERN.fullmatch(str(authorized.get("reason_digest") or "")))
            and correlation_ids.get(spec.policy.submit.name) == policy_corr
            and policy_corr not in write_corr_set
            and policy.get("original_url_digest") == authorized["original_url_digest"]
            and _present(submitted.get("submitted_at")) and policy.get("submitted_at") == submitted["submitted_at"]
            and policy.get("native_correlation_id") == submitted.get("correlation_id")
            and policy.get("processing_state") == spec.policy.quarantine_stage and policy.get("intake_method") == "URL"
            and isinstance(policy.get("policy"), str) and policy["policy"] in spec.policy.blocked_policies
            and _present(authorized.get("source_id")) and policy.get("source_id") == authorized["source_id"]
            and policy.get("resolution_absent") is True and type(policy.get("evidence_count")) is int
            and policy["evidence_count"] == 0 and type(policy.get("version")) is int and policy["version"] > 1
            and all(page.get("intake_id") == submitted.get("intake_id")
                    and page.get("intake_version") == policy["version"]
                    and "next_cursor" in page and page["next_cursor"] is None
                    and "previous_cursor" in page and page["previous_cursor"] is None
                    for page in (history, evidence))
            and _present(evidence.get("observed_at")) and evidence.get("through_at") == evidence.get("observed_at")
            and history.get("through_sequence") == len(trail) == policy["version"]
            and native_policy_trail_valid(
                policy.get("transitions"),
                submission=submitted,
                submitter_id=_as_dict(scope.get("account_ids")).get("primary"),
                recorded_policy_state=policy.get("policy"),
            )
        )
        if not policy_proven:
            problems.append("native policy quarantine and no-retrieval proof missing or different")
    writes = _as_dict(entry.get("requests")).get("business_writes")
    if not isinstance(writes, int) or isinstance(writes, bool) or writes < len(spec.writes):
        problems.append("business write count below the journey's writes")
    raw_checks = entry.get("checks")
    if not isinstance(raw_checks, list) or not raw_checks:
        problems.append("journey checks missing")
    else:
        malformed_checks = False
        failed_checks: list[str] = []
        passed_checks: Counter[str] = Counter()
        for item in raw_checks:
            if (
                not isinstance(item, dict)
                or not _nonempty_str(item.get("name"))
                or type(item.get("ok")) is not bool
                or not _nonempty_str(item.get("dependency"))
            ):
                malformed_checks = True
                continue
            name = item["name"]
            if item["ok"]:
                passed_checks[name] += 1
            else:
                failed_checks.append(name)
        if malformed_checks:
            problems.append("journey recorded malformed check")
        if failed_checks:
            problems.append(f"journey recorded failed checks: {failed_checks[:5]}")
        # Every check a completed run records, as often as it records it.
        reading = {spec.read.actor, *(extra.actor for extra in spec.extra_reads)}
        required_checks = [
            *(
                name
                for slot in spec.actors
                for name in (
                    f"session:{slot}_password_login",
                    f"session:{slot}_resolves_account",
                    f"actor:{slot}_authoritative_roles",
                    f"actor:{slot}_not_platform_admin",
                )
            ),
            f"read:{spec.read.name}",
            *(
                f"read:{spec.read.name}:{proof}"
                for proof in ("live", "provenance", "model_provenance")
            ),
            *(f"read:{spec.read.name}:capture:{name}" for name in spec.read.capture),
            *(f"read:{extra.name}" for extra in spec.extra_reads),
            "read:record_identity",
            *(
                f"grant:{slot}_authorized_read"
                for slot in spec.granted_actors
                if slot not in reading
            ),
            "runtime:bff_release_binding",
            "grant:distinct_evidence",
            f"read:{spec.read.name}:scope_binding",
            f"readback:{spec.readback.name}:scope_binding",
            "negative:cross_tenant_denied",
            "negative:wrong_role_denied",
            "readback:durable_state_change",
            "readback:outcome_receipt",
            "audit:distinct_requests",
            *(
                f"grant:{slot}_{proof}"
                for slot in spec.granted_actors
                for proof in ("served_decision", "tenant_binding")
            ),
            *(f"read:{spec.read.name}:{path.split('.')[-1]}" for path in spec.allowed_values),
        ]
        if spec.record_key:
            required_checks.extend(
                [
                    f"read:{spec.read.name}:record_binding",
                    f"readback:{spec.readback.name}:record_binding",
                ]
            )
        if spec.tenant_paths:
            required_checks.extend(
                [
                    f"read:{spec.read.name}:tenant_binding",
                    f"readback:{spec.readback.name}:tenant_binding",
                ]
            )
        for step in spec.writes:
            required_checks.extend([f"write:{step.name}", f"audit:{step.name}"])
            required_checks.extend(f"write:{step.name}:capture:{name}" for name in step.capture)
        if spec.disclosure_keys:
            required_checks.append("disclosure:workspace_payload")
        if spec.ui_checks:
            required_checks.append("ui:live_browser")
            required_checks.extend(f"ui:{check.name}" for check in spec.ui_checks)
        if spec.job is not None:
            required_checks.extend(
                ["job:terminal_succeeded", "job:business_result", "job:durable_result"]
            )
        if spec.journey_id == "operations":
            required_checks.extend(
                [
                    "read:foreign_issue_binding",
                    "read:transition_admission",
                    "write:transition:review_record",
                    "readback:transition_outcome",
                ]
            )
            if "storeId" in _as_dict(outcomes.get("transition_body")):
                required_checks.append("read:transition_store_binding")
        if spec.journey_id == "growth":
            required_checks.extend(
                [
                    "read:read_adlift_report:report_id",
                    "read:read_adlift_report:version",
                    "read:read_adlift_report:treatment_scope",
                    "read:price_action_admission",
                    "read:price_action_separation",
                    "read:price_action_trail",
                    "read:price_action_optimization",
                    "write:adlift_job:live",
                    "readback:price_action_outcome",
                ]
            )
            if any(
                _as_dict(ref).get("post_mode") == ADLIFT_POST_SYNCHRONOUS for ref in job_refs
            ):
                required_checks.append("write:adlift_job:sync_result")
            if authorized_actions.get("price_action") == "approve":
                required_checks.append("write:price_action:approval_record")
            elif str(authorized_actions.get("price_action")) in PRICEOPS_RESULTS:
                required_checks.append("write:price_action:result")
        if spec.journey_id == "intake":
            required_checks.extend(
                [
                    "read:decision_admission",
                    "read:decision_fields",
                    "readback:intake_decision_outcome",
                    "readback:intake_submission_unchanged",
                ]
            )
            if str(authorized_actions.get("decide")) in {"create", "revise", "duplicate"}:
                required_checks.extend(["read:listing_inventory", "readback:target_listing_live"])
            if str(authorized_actions.get("decide")) in {"revise", "duplicate"}:
                required_checks.extend(
                    ["read:target_listing_binding", "read:target_snapshot_evidence"]
                )
        if spec.journey_id == "governance":
            # Decision is verified via snapshot/auditRows; export via canonical /audit/evidence/*.
            required_checks.extend(
                [
                    "read:governance_history",
                    "negative:decision_role_export_denied",
                    "negative:cross_tenant_export_denied",
                    "write:export_evidence_package:metadata",
                    "readback:governance_written_decision",
                    "audit:decision",
                    "readback:exporter_evidence_exports",
                    "readback:exporter_served_decision",
                ]
            )
        if spec.journey_id == "franchise":
            required_checks.append("readback:written_record_identity")
        if spec.journey_id == "expansion":
            required_checks.extend(
                [
                    # Solve and submit check their reply and the fresh GET.
                    *["write:solve:live_lease_provenance"] * 2,
                    *["write:submit:live_lease_provenance"] * 2,
                    "write:decide:live_lease_provenance",
                    f"read:approver_{spec.read.name}:live",
                    f"readback:approver_{spec.readback.name}",
                    f"readback:approver_{spec.readback.name}:live",
                    "preflight:existing_disclosure_prerequisite",
                    "read:operator_solve_binding",
                    "read:prior_solve_time",
                    "write:solve:projection_validity",
                    "write:solve:workflow_audit",
                    "readback:solve_readback:record_binding",
                    "readback:solve_readback:scope_binding",
                    "readback:solve_readback:tenant_binding",
                    "write:solve:fresh_projection",
                    "write:solve:existing_disclosure_still_valid",
                    "readback:submit_readback:record_binding",
                    "readback:submit_readback:scope_binding",
                    "readback:submit_readback:tenant_binding",
                    "write:submit:fresh_projection",
                    "write:decide:approval_record",
                    "readback:written_record_identity",
                    *(
                        f"{stage}:approver_{name}:{bound}"
                        for stage, name in (
                            ("read", spec.read.name),
                            ("readback", spec.readback.name),
                        )
                        for bound in (
                            "record_binding", "scope_binding", "tenant_binding", "same_record"
                        )
                    ),
                    "readback:approver_served_decision",
                ]
            )
        if spec.policy is not None:
            required_checks.extend(
                ["policy:blocked_source_rejected", f"audit:{spec.policy.submit.name}"]
            )
        missing_checks = sorted((Counter(required_checks) - passed_checks).elements())
        if missing_checks:
            problems.append(f"journey missing required checks: {missing_checks[:5]}")
        # A check no recorded branch accounts for contradicts that branch.
        unexpected_checks = sorted((passed_checks - Counter(required_checks)).elements())
        if unexpected_checks:
            problems.append(f"journey recorded unexpected checks: {unexpected_checks[:5]}")
    if entry.get("blockers"):
        problems.append("journey recorded blockers")
    if "first_failure" not in entry:
        problems.append("journey missing first_failure")
    elif entry["first_failure"] is not None:
        problems.append("journey recorded first_failure")
    return problems


def _release_drift(
    receipt: Mapping[str, Any], *, expected_sha: str, expected_digest: str
) -> dict[str, list[str]]:
    """Who did not name the expected release, by the release fact concerned.

    The receipt's own ``release`` block is only what the run was asked to bind.
    The scope, the anonymous API read and each journey's BFF read (API and Web)
    are what it was actually given.
    """

    drift: dict[str, list[str]] = {"release_sha": [], "manifest_digest": [], "release_profile": []}
    for key, _ in scope_release_failures(
        _as_dict(receipt.get("scope_authorization")),
        release_sha=expected_sha,
        manifest_digest=expected_digest,
    ):
        drift[key].append(f"scope:{key}")
    expected = ReleaseBinding(expected_sha, expected_digest, RELEASE_PROFILE_FULL, "")
    served = [("api", _as_dict(receipt.get("release")).get("api_identity"), False)]
    # A journey that is missing or did not pass is already refused by its own
    # check, with its own first failure; it may never have reached the BFF.
    served.extend(
        (journey_id, _as_dict(entry).get("release_identity"), True)
        for journey_id, entry in _as_dict(receipt.get("journeys")).items()
        if journey_id in JOURNEYS_BY_ID and _as_dict(entry).get("status") == STATUS_PASSED
    )
    for source, identity, include_web in served:
        for name, _, _ in release_identity_failures(
            _as_dict(identity), expected, include_web=include_web
        ):
            key = name.removeprefix("runtime:")
            fact = key.removeprefix("web_").removesuffix("_valid")
            drift[fact].append(f"{source}:{key}")
    return drift


def verify_receipt(
    receipt: Mapping[str, Any] | None,
    *,
    expected_sha: str,
    expected_digest: str,
    release_profile: str,
) -> list[ReceiptCheck]:
    """One check per requirement; every one must hold for full acceptance."""

    checks: list[ReceiptCheck] = []

    def add(ok: bool, name: str, detail: str, dependency: str = "business-journey") -> None:
        checks.append(ReceiptCheck(bool(ok), name, detail, dependency))

    if release_profile != RELEASE_PROFILE_FULL:
        add(
            False,
            "business_journeys:admission",
            f"release profile {release_profile!r} has no full business acceptance admission",
            "release-profile",
        )
        return checks
    if not isinstance(receipt, Mapping):
        add(False, "business_journeys:receipt", "no six-journey business acceptance receipt")
        for journey_id in JOURNEY_IDS:
            add(False, f"business_journey:{journey_id}", "BLOCKED: no receipt")
        return checks

    add(
        receipt.get("kind") == RECEIPT_KIND
        and receipt.get("schema_version") == RECEIPT_SCHEMA_VERSION,
        "business_journeys:schema",
        f"kind={receipt.get('kind')} schema_version={receipt.get('schema_version')}",
    )
    add(
        receipt.get("offline_fixture") is False,
        "business_journeys:live_receipt",
        f"offline_fixture={receipt.get('offline_fixture')}",
        "data-binding",
    )
    add(
        receipt.get("evidence_class") == EVIDENCE_LIVE
        and _as_dict(receipt.get("scope_authorization")).get("evidence_class") == EVIDENCE_LIVE
        and command_evidence_class(_as_dict(receipt.get("command")).get("argv", [])) == EVIDENCE_LIVE,
        "business_journeys:evidence_class",
        "full acceptance requires matching LIVE receipt, scope and command evidence class; "
        "SIMULATED, ambiguous or conflicting argv is refused even after resealing",
        "data-binding",
    )
    scope_auth = _as_dict(receipt.get("scope_authorization"))
    add(
        _nonempty_str(scope_auth.get("authorized_by"))
        and _nonempty_str(scope_auth.get("authorization_ref")),
        "business_journeys:scope_authorization",
        (
            f"authorized_by={scope_auth.get('authorized_by')!r} "
            f"authorization_ref={scope_auth.get('authorization_ref')!r}"
        ),
        "scope-authorization",
    )
    add(
        receipt.get("runner") == runner_identity(),
        "business_journeys:runner",
        "runner path and source digest must match this verifier's runner",
        "release",
    )
    sealed = receipt.get("receipt_digest") == receipt_digest(receipt)
    add(
        sealed,
        "business_journeys:receipt_digest",
        "digest recomputed" if sealed else "receipt was altered after sealing",
    )
    release = _as_dict(receipt.get("release"))
    command = _as_dict(receipt.get("command"))
    argv = command.get("argv")
    expected_sha = expected_sha.strip().lower()
    expected_digest = expected_digest.strip().lower()
    cmd_sha_ok, cmd_sha = command_expected_sha(argv)
    cmd_digest_ok, cmd_digest = command_expected_manifest_digest(argv)
    raw_journeys = receipt.get("journeys")
    journeys = _as_dict(raw_journeys)
    drift = _release_drift(receipt, expected_sha=expected_sha, expected_digest=expected_digest)
    add(
        bool(SHA_PATTERN.fullmatch(expected_sha))
        and receipt.get("source_sha") == expected_sha
        and release.get("release_sha") == expected_sha
        and cmd_sha_ok
        and (cmd_sha is None or cmd_sha == expected_sha)
        and not drift["release_sha"],
        "business_journeys:release_sha",
        (
            f"expected={expected_sha or '<missing>'} source={receipt.get('source_sha')} "
            f"release={release.get('release_sha')} command={cmd_sha if cmd_sha_ok else '<invalid>'} "
            f"notServedBy={drift['release_sha'][:8]}"
        ),
        "release",
    )
    add(
        bool(DIGEST_PATTERN.fullmatch(expected_digest))
        and release.get("manifest_digest") == expected_digest
        and cmd_digest_ok
        and (cmd_digest is None or cmd_digest == expected_digest)
        and not drift["manifest_digest"],
        "business_journeys:manifest_digest",
        (
            f"expected={expected_digest or '<missing>'} receipt={release.get('manifest_digest')} "
            f"command={cmd_digest if cmd_digest_ok else '<invalid>'} "
            f"notServedBy={drift['manifest_digest'][:8]}"
        ),
        "release",
    )
    add(
        release.get("sealed_release_profile") == RELEASE_PROFILE_FULL
        and release.get("full_profile_admitted") is True
        and not release.get("errors")
        and not drift["release_profile"],
        "business_journeys:sealed_profile",
        (
            f"sealed={release.get('sealed_release_profile')} "
            f"admitted={release.get('full_profile_admitted')} "
            f"notServedBy={drift['release_profile'][:8]}"
        ),
        "release-profile",
    )
    add(
        isinstance(argv, list)
        and bool(argv)
        and all(isinstance(part, str) for part in argv)
        and argv[0].endswith(RUNNER_PATH)
        and type(command.get("exit_code")) is int
        and command.get("exit_code") == 0,
        "business_journeys:command_exit",
        f"argv0={argv[0] if isinstance(argv, list) and argv else '<missing>'} "
        f"exit_code={command.get('exit_code')}",
    )
    summary = _as_dict(receipt.get("summary"))
    add(
        receipt.get("selection") == list(JOURNEY_IDS)
        and command_selected_journeys(argv) == list(JOURNEY_IDS)
        and receipt.get("complete_selection") is True
        and summary.get("status") == STATUS_PASSED
        and summary.get("statuses") == {journey_id: STATUS_PASSED for journey_id in JOURNEY_IDS}
        and summary.get("full_acceptance_eligible") is True
        and isinstance(raw_journeys, dict)
        and not (set(raw_journeys) - set(JOURNEY_IDS)),
        "business_journeys:complete_selection",
        (
            f"selection={receipt.get('selection')} status={summary.get('status')} "
            f"eligible={summary.get('full_acceptance_eligible')}"
        ),
    )
    forbidden = _forbidden_keys(receipt)
    add(
        not forbidden,
        "business_journeys:no_secret_fields",
        "none" if not forbidden else f"paths={forbidden[:5]}",
        "data-binding",
    )
    earlier_identities: set[tuple[str, str]] = set()
    for journey_id in JOURNEY_IDS:
        entry = _as_dict(journeys.get(journey_id))
        try:
            problems = journey_receipt_problems(JOURNEYS_BY_ID[journey_id], entry)
            used = used_identities(audit_identities(entry))
            if not used.isdisjoint(earlier_identities):
                problems.append("audit evidence already stands for another journey's request")
            earlier_identities |= used
        except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as exc:
            # Unverifiable evidence blocks its own journey, never the report.
            problems = [f"journey evidence could not be evaluated: {type(exc).__name__}"]
        add(
            not problems,
            f"business_journey:{journey_id}",
            f"status={entry.get('status') or 'BLOCKED: missing'}"
            + (f" problems={problems[:6]}" if problems else ""),
        )
    return checks


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_gate_module() -> Any:
    spec = importlib.util.spec_from_file_location("odp_check_live_e2e_gate_journeys", LIVE_E2E_GATE)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise RuntimeError(f"cannot load {LIVE_E2E_GATE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def default_output_path(evidence_class: str = EVIDENCE_LIVE) -> Path:
    """Return the default receipt output path for the requested evidence class."""
    if evidence_class == EVIDENCE_SIMULATED:
        if (
            DEFAULT_SIMULATED_OUTPUT == _CANONICAL_DEFAULT_SIMULATED_OUTPUT
            and DEFAULT_OUTPUT != _CANONICAL_DEFAULT_OUTPUT
        ):
            return DEFAULT_OUTPUT.with_name(DEFAULT_SIMULATED_OUTPUT_NAME)
        return DEFAULT_SIMULATED_OUTPUT
    return DEFAULT_OUTPUT


def _simulated_output_conflict(output: Path) -> str | None:
    """Refuse SIMULATED output paths that target the LIVE default or an existing non-SIMULATED file."""
    resolved = output.expanduser().resolve(strict=False)
    live_default = DEFAULT_OUTPUT.expanduser().resolve(strict=False)
    if resolved == live_default:
        return (
            f"SIMULATED output path {output} cannot target the LIVE default receipt path "
            f"({DEFAULT_OUTPUT}); omit --output or pass a dedicated simulated path"
        )
    if output.exists():
        try:
            existing = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return (
                f"refusing to overwrite unreadable/non-JSON file {output} with SIMULATED receipt "
                f"({type(exc).__name__})"
            )
        if (
            not isinstance(existing, dict)
            or existing.get("kind") != RECEIPT_KIND
            or existing.get("evidence_class") != EVIDENCE_SIMULATED
        ):
            return (
                f"refusing to overwrite existing LIVE or non-SIMULATED receipt at {output}; "
                "pass a separate --output path for SIMULATED receipts"
            )
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", 1)[0], allow_abbrev=False,
    )
    parser.add_argument("--api-url", default=os.environ.get(API_URL_ENV, ""))
    parser.add_argument("--web-url", default=os.environ.get(WEB_URL_ENV, ""))
    parser.add_argument("--expected-sha", default=os.environ.get(EXPECTED_SHA_ENV, ""))
    parser.add_argument(
        "--release-manifest",
        type=Path,
        default=_env_path(RELEASE_MANIFEST_ENV),
        help="Immutable admitted manifest of the deployed release.",
    )
    parser.add_argument(
        "--expected-manifest-digest", default=os.environ.get(MANIFEST_DIGEST_ENV, "")
    )
    parser.add_argument(
        "--scope",
        type=Path,
        default=_env_path(SCOPE_ENV),
        help="Journey scope authorization bound to this release.",
    )
    parser.add_argument(
        "--journey",
        action="append",
        choices=list(JOURNEY_IDS),
        help="Journey selector (repeatable); default runs all six.",
    )
    parser.add_argument("--job-deadline-seconds", type=float, default=600.0)
    parser.add_argument("--poll-interval-seconds", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument(
        "--evidence-class", choices=EVIDENCE_CLASSES, default=EVIDENCE_LIVE,
        help="LIVE needs a full-profile release. SIMULATED runs only on a dev-admin release in "
        "the simulation tenant and never grants full acceptance.",
    )
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="Permit HTTP only for an explicitly controlled non-production target.",
    )
    args = parser.parse_args(argv)
    if args.output is None:
        args.output = default_output_path(args.evidence_class)
    return args


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(raw_argv)
    resolved_class = command_evidence_class([RUNNER_PATH, *raw_argv])
    if resolved_class is None or resolved_class != args.evidence_class:
        print(
            "Business journeys [BLOCKED]: ambiguous or conflicting --evidence-class "
            "options; refusing without writing receipt"
        )
        return 1
    scope_document, _ = load_json_file(args.scope, label="journey scope")
    if isinstance(scope_document, Mapping):
        scope_class = _scope_evidence_class(scope_document)
        if scope_class is None or scope_class != args.evidence_class:
            print(
                "Business journeys [BLOCKED]: scope evidence_class differs from or is "
                "incompatible with requested --evidence-class; refusing without writing receipt"
            )
            return 1
    if args.evidence_class == EVIDENCE_SIMULATED:
        conflict = _simulated_output_conflict(args.output)
        if conflict is not None:
            print(f"Business journeys [SIMULATED]: BLOCKED ({conflict})")
            return 1
    gate = _load_gate_module()
    manifest, manifest_error = load_json_file(args.release_manifest, label="release manifest")
    binding = bind_release(
        manifest,
        expected_sha=args.expected_sha,
        expected_digest=args.expected_manifest_digest,
        caller_profile=os.environ.get(RELEASE_PROFILE_ENV, ""),
        load_error=manifest_error,
    )
    run_id = f"journey-{binding.release_sha[:12] or 'unbound'}-{int(time.time())}"

    def client(url: str, transport: str = "") -> tuple[Any, str]:
        if not url:
            return None, ""
        try:
            base = gate._normalize_origin(url, allow_http=args.allow_http)
        except ValueError:
            return None, ""
        return (
            gate.UrllibHttpClient(
                base,
                timeout=args.timeout,
                bearer_token="",
                operator_role="",
                operator_subject="",
                operator_tenant="",
                correlation_id=run_id,
                transport_token=transport,
            ),
            base,
        )

    web, web_base = client(args.web_url)
    api, _ = client(args.api_url, os.environ.get(API_TRANSPORT_TOKEN_ENV, "").strip())
    origin = ""
    if web_base:
        parsed = urllib.parse.urlsplit(web_base)
        origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))

    receipt = run_journeys(
        binding=binding,
        scope_document=scope_document,
        selection=args.journey,
        web=web,
        web_origin=origin,
        api=api,
        environ=os.environ,
        command=[RUNNER_PATH, *raw_argv],
        now=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        evidence_class=args.evidence_class,
        run_id=run_id,
        job_deadline_seconds=args.job_deadline_seconds,
        poll_interval_seconds=args.poll_interval_seconds,
        ui_driver=PlaywrightUiDriver(),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = receipt["summary"]
    print(
        f"Business journeys [{receipt['evidence_class']}]: {summary['status']} "
        f"statuses={summary['statuses']}"
    )
    for journey_id, entry in receipt["journeys"].items():
        for blocker in entry["blockers"]:
            print(
                f"  - {journey_id} {blocker['check']} [{blocker['dependency']}]: {blocker['detail']}"
            )
    print(f"receipt={args.output}")
    return int(receipt["command"]["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
