#!/usr/bin/env python3
"""Ephemeral Staging Lifecycle Manager.

Manages the creation, validation, cleanup, and orphan scanning of short-lived,
release-scoped staging environments in accordance with the ODay Plus Ephemeral
Staging Architecture Plan (ODP-DEPLOY-EPHEMERAL-STAGING-PROD-ROLLOUT-PLAN).

Key Guarantees:
1. Every ephemeral staging instance is strictly scoped by a unique ``release_id``.
2. Isolated database/schema, bucket, dedicated service accounts, IAM, Cloud Run
   services, and Pub/Sub messaging are created with release-scoped names & labels.
3. Cloud Scheduler triggers start in a PAUSED state.
4. Label-capable resources carry immutable tracking labels (owner, created_at,
   expires_at, ephemeral=true, managed_by=terraform, release_id, candidate_sha,
   manifest_digest_prefix); unsupported child resources are tracked by the
   release-scoped ownership manifest.
5. Cleanup operates ONLY via exact label matching; broad wildcards are forbidden.
6. Failed staging runs are retained for debugging up to 24 hours by default.
   TTL extensions require explicit owner and documented reason (max 168h / 7d).
7. An orphan scanner detects expired or unmanaged ephemeral staging resources
   and triggers remediation or automated safe cleanup.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from product_ops.deployment.release_manifest import (  # noqa: E402
    ALEMBIC_REVISION_PATTERN,
    load_manifest,
    manifest_release_profile,
)
from product_ops.deployment.staging_snapshot import (  # noqa: E402
    staging_snapshot_uri_error,
    valid_staging_snapshot_counts,
    validate_staging_snapshot_sql,
)

# --- Validation Regex Patterns ---

RELEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SHA256_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
CANDIDATE_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
IMAGE_DIGEST_PATTERN = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
TENANT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$")
PROJECT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
SERVICE_ACCOUNT_EMAIL_PATTERN = re.compile(
    r"^[a-z][a-z0-9-]{5,29}@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com$"
)

# Derived tenant ids are RFC 4122 UUIDv5 values: the runtime stores tenant_id in
# PostgreSQL UUID columns (core.tenants, core.stores, identity.*, intake.*), so a
# non-UUID tenant fails every tenant-scoped read. Terraform derives the same value
# with uuidv5("url", ...); the lowercase 36-character form also satisfies the
# module's tenant_id validation and is usable as a GCP label value verbatim.
TENANT_ID_UUID_NAMESPACE = uuid.NAMESPACE_URL
TENANT_ID_UUID_NAME_PREFIX = "oday-plus:ephemeral-staging:tenant:"

DEFAULT_TTL_HOURS = 24
MAX_TTL_HOURS = 168  # 7 days max allowed extension
DEFAULT_EPHEMERAL_STATE_DIR = Path("/tmp/oday-plus-ephemeral-staging")
DEFAULT_EPHEMERAL_MODULE_DIR = Path("infra/terraform/modules/ephemeral_staging")
# Applied and executed on its own before the rest of the release; see
# make_terraform_creation_executor.
STAGING_MIGRATION_JOB_ADDRESS = "google_cloud_run_v2_job.staging_migration"
STAGING_SQL_BUCKET_ACCESS_ADDRESS = "google_storage_bucket_iam_member.staging_sql_backup_drill"
STAGING_MIGRATION_EXECUTE_ATTEMPTS = 3
STAGING_MIGRATION_RETRY_SECONDS = 60.0
LIFECYCLE_STATE_VERSION = 1

# These are the only outputs the Runtime Release staging branch may use as
# runtime authority.  Foundation inputs (project, region, network, Cloud SQL
# instance and KMS/deployer identity) remain workflow/environment inputs; all
# release-scoped endpoints, jobs, tenant and identities must come from this
# Terraform handoff.
REQUIRED_STAGING_OUTPUTS: tuple[str, ...] = (
    "release_id",
    "staging_project_id",
    "created_at",
    "expires_at",
    "staging_api_uri",
    "staging_web_uri",
    "staging_api_service_name",
    "staging_web_service_name",
    "staging_web_network_endpoint_group",
    "staging_database_name",
    "staging_database_user",
    "staging_data_bucket",
    "staging_tenant_id",
    "staging_runtime_service_account",
    "staging_web_service_account",
    "staging_worker_service_account",
    "staging_migration_job_name",
    "staging_worker_job_name",
    "staging_scheduler_job_name",
    "staging_scheduler_trigger_name",
    "staging_admin_bootstrap_job_name",
    "staging_admin_account",
    "staging_cloud_sql_instance",
    "staging_api_image",
    "staging_web_image",
    "staging_worker_image",
    "staging_scheduler_image",
    "resource_labels",
    "ownership_manifest",
)

# Identity errors that start with this prefix mean existing release state was
# found but could not be read or parsed. That state must be preserved: it is
# indistinguishable from a live release, so neither an apply nor a
# failure-path cleanup may run against it.
UNVERIFIABLE_STATE_PREFIX = "Existing release state is unverifiable"

# The tfvars sidecar is the only authoritative record of what an existing
# release actually is. Validating it field-by-field is not enough: every
# comparison is skipped when the stored value is absent, so a truncated bundle
# (in the limit, ``{}``) reads as "no conflict" and lets a rerun overwrite the
# sidecars and apply against state whose real identity nobody can prove. A
# rerun is therefore only allowed when *every* field below is present.
IMMUTABLE_RELEASE_IDENTITY_FIELDS: tuple[str, ...] = (
    "release_id",
    "project_id",
    "region",
    "tenant_id",
    "candidate_sha",
    "manifest_digest",
    "api_image",
    "web_image",
    "worker_image",
    "scheduler_image",
    "created_at",
    "owner_task_id",
)


# ODP-CORE-OPS-RELEASE-PROFILE-001: the admitted release profiles an ephemeral
# staging runtime may serve. Mirrors the release_manifest profiles whose
# admissible environments include staging (pinned, not imported; bound by
# tests/release/test_release_profile.py). Staging used to set no
# ODP_RELEASE_PROFILE at all, so every staging runtime defaulted to ``full`` and
# claimed model readiness whatever manifest it was rehearsing.
STAGING_RELEASE_PROFILES: tuple[str, ...] = ("full", "core-ops")
STAGING_AUDIT_RECOVERY_ROLE_ENV = "ODP_STAGING_AUDIT_RECOVERY_OBJECT_GET_ROLE"
#: Profiles that claim production model readiness (as in the live E2E gate).
MODEL_READINESS_CLAIMING_PROFILES: frozenset[str] = frozenset({"full"})
#: The canonical live E2E gate. Staging reuses its model assertions verbatim
#: rather than restating them, so the two cannot drift apart.
LIVE_E2E_GATE_PATH = Path(__file__).resolve().parents[2] / "delivery_toolchain/e2e/check_live_e2e_gate.py"
LEARNINGHUB_MODELS_PATH = "/api/v1/learninghub/models"
_live_e2e_gate_module: Any = None

# ODP-CORE-OPS-STAGING-LIVE-GATE-001: staging runs the complete live E2E gate,
# so it needs a smoke principal of its own. It is the release-scoped runtime
# service account the verify operator already is (Terraform creates and
# destroys it with the release). The API trusts it only through the
# Terraform-rendered ODP_AUTH_PRINCIPAL_MAP, keyed by that account's numeric
# id, for a release-bound token audience; there is no password, no new
# secret, no IAM binding, and nothing from dev (ODP_DEV_ADMIN_*,
# ODP_OPERATOR_SMOKE_*, ODP_AUTH_PRINCIPAL_MAP_SECRET). Both values are pinned
# in infra/terraform/modules/ephemeral_staging/main.tf and bound by tests.
STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX = "urn:odp:staging-smoke:"
#: Composite read roles the live gate's operator, model, integration and
#: audit reads require (same set as the dev smoke principal).
STAGING_SMOKE_ROLES: tuple[str, ...] = ("operations_manager", "model_owner", "data_owner")
#: The module hard-codes ODP_EXTERNAL_PROVIDER_MODE=disabled on every staging
#: container; the gate is held to that posture and expects no provider.
STAGING_EXTERNAL_PROVIDER_MODE = "disabled"
# ODP-STAGING-PASSWORD-RUNTIME-WIRING-261114: the staging Web custom domain
# is only console-staging.oday-plus.com.tw (ODP-EPHEMERAL-STAGING-ROLLOUT-001
# acceptance). Human password sign-in redirects to ODP_WEB_BASE_URL and sets
# its host-only __Host- session cookie there, so the Web must be configured
# with this exact origin, not its Cloud Run URL: the Web derives no alias for a
# custom domain and a request on it would otherwise be redirected to run.app
# without the cookie. generate_tfvars writes it; the module's staging_web
# refuses to plan without it.
STAGING_WEB_PUBLIC_ORIGIN = "https://console-staging.oday-plus.com.tw"
# The staging foundation serves that origin through one persistent global
# external HTTPS load balancer (infra/terraform/load_balancer.tf with
# environment = "staging"); every load balancer resource carries this name,
# and the Google-managed certificate is attached to its target proxy. Each
# release's serverless NEG is attached to its backend service by the
# web_custom_domain verify stage and detached before the release is destroyed.
STAGING_WEB_LOAD_BALANCER_NAME = "oday-staging-web-lb"
# A backend change reaches every Google front end within minutes.
STAGING_WEB_CUSTOM_DOMAIN_DEADLINE_SECONDS = 600.0
STAGING_WEB_CUSTOM_DOMAIN_POLL_SECONDS = 15.0
# ODP-EPHEMERAL-STAGING-ROLLOUT-001: staging has no Google user OAuth (D15),
# so the live gate proves password sign-in on every release (the gate's
# GateConfig.password_journey). It signs in through STAGING_WEB_PUBLIC_ORIGIN
# as a release-scoped first platform_admin: Terraform generates its one-time
# bootstrap secret and its sign-in password per release into two release-owned
# secrets, the release's admin bootstrap job creates it with the product's
# own `python -m shared.identity.bootstrap`, and the gate performs the
# first-login rotation. The account lives only in the release database and is
# destroyed with it; no dev input (ODP_DEV_ADMIN_*, credential bundles) is read.
# The passwords are read from Secret Manager only inside the live gate stage and
# never leave its memory (the stage redacts them from every detail).
STAGING_ADMIN_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
#: An Operator Console role the pure platform_admin does not hold (the gate's
#: wrong-role probe); the same one dev uses.
STAGING_ADMIN_DENIED_ROLE = "cs-lead"
STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS = 600.0
STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS = 10.0
#: The only fields of the gate's ``web_login_attempts`` a receipt may carry.
WEB_LOGIN_ATTEMPT_FIELDS = (
    "path", "attempt", "at", "elapsed_seconds", "status", "transport_failed",
)
WEB_LOGIN_ATTEMPT_AT_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}\+00:00"
)


def staging_smoke_token_audience(release_id: str) -> str:
    """The release-bound audience the staging API accepts smoke tokens for."""

    return STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX + release_label_value(release_id)


def staging_live_gate_config(
    outputs: Mapping[str, Any],
    *,
    release_profile: str,
    manifest_digest: str,
    bearer_token: str,
    api_transport_token: str,
    admin_password: str = "",
    admin_initial_password: str = "",
) -> Any:
    """Build the live E2E gate config for one release from its Terraform outputs.

    Every input comes from the immutable output handoff, the admitted
    manifest, or (the two admin passwords) this release's own secrets.
    Nothing is read from the process environment, so dev-admin credentials or
    the dev smoke principal can never reach a staging run. The Web is the
    governed origin: its CSRF boundary trusts only ODP_WEB_BASE_URL, so the
    password journey runs there, through the console-staging load balancer
    (and fails closed until that domain serves this release).
    """

    gate = _live_e2e_gate()
    labels = outputs.get("resource_labels")
    labels = labels if isinstance(labels, Mapping) else {}
    account = outputs.get("staging_admin_account")
    account = account if isinstance(account, Mapping) else {}
    return gate.GateConfig(
        api_url=str(outputs.get("staging_api_uri", "")).strip().rstrip("/"),
        web_url=STAGING_WEB_PUBLIC_ORIGIN,
        expected_sha=str(labels.get("candidate_sha", "")).strip().lower(),
        bearer_token=bearer_token,
        api_transport_token=api_transport_token,
        operator_role=",".join(STAGING_SMOKE_ROLES),
        expected_deployment="staging",
        operator_tenant=str(outputs.get("staging_tenant_id", "")).strip(),
        required_provider_ids=(),
        external_provider_mode=STAGING_EXTERNAL_PROVIDER_MODE,
        worker_deadline_seconds=STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS,
        poll_interval_seconds=STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS,
        release_profile=release_profile,
        expected_manifest_digest=manifest_digest.strip().lower(),
        bootstrap_admin_username=str(account.get("username") or "").strip(),
        bootstrap_admin_password=admin_password,
        dev_admin_initial_password=admin_initial_password,
        dev_admin_denied_role=STAGING_ADMIN_DENIED_ROLE,
    )


def _web_login_attempts_proof(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The gate's anonymous Web login tries, admitted field by field.

    Every value must be one the gate itself can record; anything else (a query
    string, free text, an extra field, a gap in the numbering) refuses the whole
    record, because a dropped row would hide a retry. The refusal never repeats
    the value.
    """

    gate = _live_e2e_gate()
    rows = report.get("web_login_attempts", [])
    refused = ValueError("live gate web_login_attempts record is malformed")
    if type(rows) is not list:
        raise refused
    tries = {"/operator": 0, "/login": 0}
    proof: list[dict[str, Any]] = []
    for row in rows:
        if type(row) is not dict or set(row) != set(WEB_LOGIN_ATTEMPT_FIELDS):
            raise refused
        path, attempt, at, elapsed, status, transport_failed = (
            row[name] for name in WEB_LOGIN_ATTEMPT_FIELDS
        )
        if type(path) is not str or path not in tries:
            raise refused
        tries[path] += 1
        if type(at) is not str or not WEB_LOGIN_ATTEMPT_AT_PATTERN.fullmatch(at):
            raise refused
        try:
            datetime.fromisoformat(at)
        except ValueError:
            raise refused from None
        if (
            type(attempt) is not int
            or attempt != tries[path]
            or attempt > gate.WEB_LOGIN_MAX_ATTEMPTS
            or type(elapsed) not in (int, float)
            or not 0 <= elapsed <= gate.WEB_LOGIN_DEADLINE_SECONDS
            or type(status) is not int
            or type(transport_failed) is not bool
            or not (status == 0 if transport_failed else 100 <= status <= 599)
        ):
            raise refused
        proof.append({name: row[name] for name in WEB_LOGIN_ATTEMPT_FIELDS})
    return proof


def staging_live_gate_proof(report: Mapping[str, Any]) -> dict[str, Any]:
    """Reduce a gate report to the secret-free proof a staging receipt carries.

    Check names and outcomes, plus the validated anonymous Web login tries: no
    request detail, URL, token or account data crosses into the publishable
    receipt.
    """

    checks = report.get("checks")
    checks = [check for check in checks if isinstance(check, Mapping)] if isinstance(checks, list) else []
    full_acceptance = report.get("full_acceptance")
    full_acceptance = full_acceptance if isinstance(full_acceptance, Mapping) else {}
    profile = report.get("release_profile")
    profile = profile if isinstance(profile, Mapping) else {}
    return {
        "ok": report.get("ok") is True,
        "release_profile": {
            "name": profile.get("name"),
            "model_readiness_claimed": profile.get("model_readiness_claimed") is True,
            "full_product_acceptance_claimed": profile.get("full_product_acceptance_claimed") is True,
        },
        "checks": [
            {"name": str(check.get("name", "")), "ok": check.get("ok") is True}
            for check in checks
        ],
        "web_login_attempts": _web_login_attempts_proof(report),
        "blocking_dependencies": [
            str(dependency) for dependency in report.get("blocking_dependencies") or []
        ],
        "full_acceptance_status": str(full_acceptance.get("status") or "BLOCKED"),
        "secret_values_redacted": True,
    }


def _live_gate_correlation_id(expected_sha: str, *, purpose: str = "live-e2e") -> str:
    return f"corr-staging-{purpose}-{expected_sha[:12]}-{int(datetime.now(UTC).timestamp())}"


def _live_gate_clients(config: Any, *, correlation_id: str) -> tuple[Any, Any]:
    """API and Web clients for the gate, each bound to one origin.

    The API is private, so its client carries the Cloud Run transport token
    (X-Serverless-Authorization). The Web client is the governed public origin
    behind the load balancer, reached as a browser reaches it: no Cloud Run
    token and no application credential (the gate requires its protected
    route to redirect an anonymous visitor to sign-in, then signs in by
    password).
    """

    gate = _live_e2e_gate()
    api = gate.UrllibHttpClient(
        gate._normalize_origin(config.api_url, allow_http=False),
        timeout=config.timeout,
        bearer_token=config.bearer_token,
        operator_role=config.operator_role,
        operator_subject=config.operator_subject,
        operator_tenant=config.operator_tenant,
        correlation_id=correlation_id,
        transport_token=config.api_transport_token,
    )
    web = gate.UrllibHttpClient(
        gate._normalize_origin(config.web_url, allow_http=False),
        timeout=config.timeout,
        bearer_token="",
        operator_role="",
        operator_subject="",
        operator_tenant="",
        correlation_id=correlation_id,
    )
    return api, web


def _live_gate_worker_driver(
    config: Any, *, job: str, region: str, project_id: str, gcloud_bin: str
) -> Any:
    """Drain the queue by executing the release-scoped worker job."""

    gate = _live_e2e_gate()

    def run(argv: Sequence[str], timeout: float) -> tuple[int, str]:
        return gate._run_subprocess([gcloud_bin, *list(argv)[1:]], timeout)

    return gate.CloudRunWorkerDriver(
        job=job,
        region=region,
        project=project_id,
        max_jobs=len(config.snapshot_provider_ids) + 4,
        timeout=max(config.worker_deadline_seconds, 60.0),
        runner=run,
    )


def _live_e2e_gate() -> Any:
    """Load the canonical live E2E gate once (stdlib-only, no runtime import)."""

    global _live_e2e_gate_module
    if _live_e2e_gate_module is None:
        spec = importlib.util.spec_from_file_location("odp_staging_live_e2e_gate", LIVE_E2E_GATE_PATH)
        if spec is None or spec.loader is None:  # pragma: no cover - packaging error
            raise RuntimeError(f"cannot load the live E2E gate from {LIVE_E2E_GATE_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _live_e2e_gate_module = module
    return _live_e2e_gate_module


def staging_audit_worm_inputs(
    release_profile: str, project_id: str, sink_uri: str, recovery_get_role: str,
) -> dict[str, str] | None:
    """Bind Full Staging to the existing Foundation's audit outputs."""
    if release_profile != "full":
        return None
    if (
        not PROJECT_ID_PATTERN.fullmatch(project_id)
        or sink_uri != f"gs://oday-staging-audit-worm-{project_id}/audit-evidence"
        or recovery_get_role != f"projects/{project_id}/roles/oday_staging_audit_evidence_get"
    ):
        raise ValueError("Full Staging requires its protected Foundation audit sink and get-only role")
    return {"foundation_sink_uri": sink_uri, "recovery_get_role": recovery_get_role}


def verify_staging_audit_foundation(
    binding: Mapping[str, str], *, project_id: str, region: str, kms_key_id: str,
) -> None:
    """Verify the exact shared bucket and the original get-only role before Terraform can grant access."""
    from shared.infrastructure.object_store.client import parse_gs_uri

    bucket_name, _ = parse_gs_uri(binding["foundation_sink_uri"])
    role_name = binding["recovery_get_role"]
    try:
        project = _live_gcloud_json(["projects", "describe", project_id], what="Staging project")
        bucket = _live_gcloud_json(
            ["storage", "buckets", "describe", f"gs://{bucket_name}", "--raw"],
            what="Staging audit bucket",
        )
        role = _live_gcloud_json(
            ["iam", "roles", "describe", role_name.rsplit("/", 1)[-1], f"--project={project_id}"],
            what="Staging audit recovery role",
        )
        access = bucket["iamConfiguration"]
        if (
            project["projectId"] != project_id or not project["projectNumber"]
            or str(bucket["projectNumber"]) != str(project["projectNumber"])
            or bucket["name"] != bucket_name
            or bucket["location"].lower() != region
            or access["uniformBucketLevelAccess"]["enabled"] is not True
            or access["publicAccessPrevention"] != "enforced"
            or bucket["versioning"]["enabled"] is not True
            or not kms_key_id or bucket["encryption"]["defaultKmsKeyName"] != kms_key_id
            or int(bucket["retentionPolicy"]["retentionPeriod"]) < 31536000
            or role["name"] != role_name or role.get("deleted") is True
            or role.get("stage") == "DISABLED"
            or role["includedPermissions"] != ["storage.objects.get"]
        ):
            raise ValueError("Staging Foundation audit policy differs from its contract")
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired):
        raise RuntimeError("Could not verify the Full Staging Foundation audit bucket and get-only role") from None


def _staging_audit_runtime_env(release_id: str, project_id: str) -> dict[str, str]:
    names = get_ephemeral_resource_names(release_id, project_id)
    return {
        "ODP_AUDIT_WORM_SINK_URI": f"gs://oday-staging-audit-worm-{project_id}/audit-evidence/releases/{release_id}",
        "ODP_AUDIT_WORM_WRITER_SERVICE_ACCOUNT": f"{names['sa_audit_writer']}@{project_id}.iam.gserviceaccount.com",
        "ODP_AUDIT_WORM_RECOVERY_SERVICE_ACCOUNT": f"{names['sa_audit_reader']}@{project_id}.iam.gserviceaccount.com",
    }


def staging_audit_worm_readback_verified(
    readback: Any, *, release_id: str, staging_runtime_sa: Any,
) -> bool:
    """Match the recorded settings to the release's established Staging identity."""
    if not isinstance(readback, Mapping) or not isinstance(staging_runtime_sa, str):
        return False
    account, separator, domain = staging_runtime_sa.partition("@")
    suffix = ".iam.gserviceaccount.com"
    project_id = domain.removesuffix(suffix)
    if not separator or not domain.endswith(suffix) or not PROJECT_ID_PATTERN.fullmatch(project_id):
        return False
    if account != get_ephemeral_resource_names(release_id, project_id)["sa_runtime"]:
        return False
    return readback == _staging_audit_runtime_env(release_id, project_id)


def _verify_live_staging_audit_env(payload: Mapping[str, Any], expected: Mapping[str, str]) -> None:
    env = _live_cloud_run_field(
        payload,
        (
            ("spec", "template", "containers", 0, "env"),
            ("spec", "template", "spec", "containers", 0, "env"),
            ("spec", "template", "spec", "template", "spec", "containers", 0, "env"),
            ("template", "containers", 0, "env"),
            ("template", "template", "containers", 0, "env"),
        ),
        field_name="Staging audit environment",
        value_type=list,
    )
    matches = [(item.get("name"), item.get("value")) for item in env
               if isinstance(item, Mapping) and item.get("name") in expected]
    if len(matches) != len(expected) or dict(matches) != expected:
        raise RuntimeError("Live Staging audit sink and identities do not match the release handoff")



def staging_release_profile_errors(
    payload: Mapping[str, Any], *, expected_profile: str
) -> list[str]:
    """Check the staging ``/readiness`` payload against the admitted profile.

    The runtime must be ready, in staging, and report exactly the admitted
    profile, valid, claiming model readiness only for ``full``. The model
    assertions themselves are :func:`staging_model_gate_checks`. Anything
    missing or malformed is an error; nothing is assumed.
    """

    errors: list[str] = []
    if expected_profile not in STAGING_RELEASE_PROFILES:
        return [f"admitted release profile {expected_profile!r} may not run in staging"]
    details = payload.get("details")
    details = details if isinstance(details, Mapping) else {}
    if payload.get("status") != "ok":
        errors.append(f"readiness status is {payload.get('status')!r}, not 'ok'")
    if details.get("deploymentMode") != "staging":
        errors.append(f"runtime deploymentMode is {details.get('deploymentMode')!r}, not 'staging'")
    profile = details.get("releaseProfile")
    profile = profile if isinstance(profile, Mapping) else {}
    claims_models = expected_profile in MODEL_READINESS_CLAIMING_PROFILES
    if not (
        profile.get("name") == expected_profile
        and profile.get("valid") is True
        and profile.get("modelReadinessClaimed") is claims_models
    ):
        errors.append(
            "runtime:release_profile: "
            f"admitted={expected_profile} runtime={profile.get('name') or '<missing>'} "
            f"valid={profile.get('valid')} "
            f"modelReadinessClaimed={profile.get('modelReadinessClaimed')}"
        )
    return errors


def staging_model_gate_checks(
    readiness: Mapping[str, Any],
    *,
    registry_status: int,
    registry_payload: Mapping[str, Any],
    registry_error: str = "",
    expected_profile: str,
) -> list[Any]:
    """Run the live E2E gate's model assertions on staging readbacks.

    Both branches are the gate's own functions, chosen by the gate's own
    ``_models_refused_in_scope``:

    * a profile that claims no model readiness, whose runtime does not report
      verified bindings, must report the limitation truthfully, keep every
      capability truthful, and have the Learning Hub registry actually refuse
      (503; or an empty listing when the runtime reports the remote registry
      as bound), with no surrogate markers;
    * otherwise -- ``full``, or any profile whose runtime claims bindings --
      the full model assertions apply: production bindings, capabilities, and
      exactly one production alias with lineage per active service.

    The ``details.models`` readback is also scanned for surrogate markers.
    Absent inputs are not assumed: they fail the respective check.
    """

    gate = _live_e2e_gate()
    details = readiness.get("details")
    models = details.get("models") if isinstance(details, Mapping) else None
    models = dict(models) if isinstance(models, Mapping) else {}
    claims_models = expected_profile in MODEL_READINESS_CLAIMING_PROFILES
    refused = gate._models_refused_in_scope(
        SimpleNamespace(model_readiness_claimed=claims_models), models
    )
    checks: list[Any] = []
    if refused:
        gate._check_model_limitation(models, checks=checks)
    else:
        gate._check_model_bindings(models, checks=checks)
    gate._check_model_capabilities(models, refused_in_scope=refused, checks=checks)
    markers = gate.find_surrogate_values(models)
    gate._check(
        checks,
        not markers,
        "runtime:model_no_surrogate_markers",
        "none" if not markers else f"paths={markers[:10]}",
        "data-binding",
    )
    response = gate.HttpResponse(
        status=registry_status,
        payload=dict(registry_payload) if isinstance(registry_payload, Mapping) else {},
        error=registry_error,
    )
    if refused:
        gate._check_model_registry_refused(
            response,
            checks=checks,
            registry_bound=models.get("learninghubRegistryBound") is True,
        )
    else:
        gate._check_model_lineage(response, checks=checks)
    return checks


class ReleaseIdentityConflict(RuntimeError):
    """Create was refused against existing release state, which stays untouched."""


class ReleaseStateUnverifiable(ReleaseIdentityConflict):
    """Existing release state exists but its immutable identity cannot be read."""


def resolve_cloud_sql_binding(
    instance: str,
    *,
    project_id: str,
    region: str,
    connection_name: str = "",
) -> tuple[str, str]:
    """Resolve a protected binding to the bare SQL name and connection name.

    Runtime Release passes GCP_CLOUD_SQL_INSTANCE as project:region:instance.
    Terraform database/user resources and gcloud export/import need the bare
    instance name. Reject conflicting identities before any state or API write.
    """
    parts = instance.strip().split(":")
    if len(parts) == 3:
        if parts[:2] != [project_id, region]:
            raise ValueError("Cloud SQL binding project/region does not match staging")
        name = parts[2]
    elif len(parts) == 1:
        name = parts[0]
    else:
        raise ValueError("Cloud SQL binding must be an instance or project:region:instance")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise ValueError("Cloud SQL binding has an invalid instance name")
    resolved = f"{project_id}:{region}:{name}"
    if connection_name.strip() and connection_name.strip() != resolved:
        raise ValueError("Cloud SQL instance and explicit connection name disagree")
    return name, resolved


# --- Data Structures ---


@dataclasses.dataclass(frozen=True)
class StagingConfig:
    release_id: str
    candidate_sha: str
    manifest_digest: str
    project_id: str
    region: str = "asia-east1"
    tenant_id: str = ""
    cloud_sql_instance_name: str = "oday-staging-db"
    cloud_sql_connection_name: str = "project:asia-east1:oday-staging-db"
    cloud_sql_service_account_email: str = ""
    restore_rehearsal_ab_service_account_emails: tuple[str, ...] = ()
    network_name: str = "oday-staging-vpc"
    subnetwork_name: str = "oday-staging-subnet"
    # These are long-lived foundation inputs and must be supplied by the
    # protected staging environment. Placeholder defaults previously allowed a
    # workflow typo to reach Terraform and fail with an unrelated provider
    # error, or worse, target the wrong foundation.
    kms_key_id: str = ""
    deployer_service_account_email: str = ""
    api_image: str = "asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "0" * 64
    web_image: str = "asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "0" * 64
    worker_image: str = "asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "0" * 64
    scheduler_image: str = "asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "0" * 64
    ttl_hours: int = DEFAULT_TTL_HOURS
    created_at: str = ""
    owner_task_id: str = ""
    additional_labels: dict[str, str] = dataclasses.field(default_factory=dict)
    # The admitted manifest's release profile; written into the runtime env so
    # the staging runtime reports the scope it is actually rehearsing.
    release_profile: str = "full"
    audit_worm: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class StagingResource:
    resource_type: str
    resource_name: str
    resource_id: str
    release_id: str
    labels: dict[str, str]
    created_at: str
    expires_at: str
    status: str = "active"


@dataclasses.dataclass
class StagingLifecycleReceipt:
    action: str
    release_id: str
    candidate_sha: str
    manifest_digest_prefix: str
    success: bool
    timestamp: str
    resources: list[dict[str, Any]]
    errors: list[str] = dataclasses.field(default_factory=list)
    remediation_required: bool = False
    remediation_notes: str = ""
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class OrphanScanResult:
    scanned_at: str
    project_id: str
    total_scanned: int
    active_count: int
    expired_count: int
    orphan_count: int
    cleaned_count: int
    failed_cleanups: int
    expired_releases: list[str]
    orphan_resources: list[dict[str, Any]]
    cleaned_resources: list[dict[str, Any]]
    alerts: list[str]
    remediation_tasks: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


# --- Core Helper Functions ---


def format_timestamp(dt: datetime) -> str:
    """Format datetime in UTC ISO 8601 string with Z suffix."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(ts_str: str) -> datetime:
    """Parse ISO timestamp or sanitized label timestamp into timezone-aware datetime."""
    cleaned = ts_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        pass

    # Try label format: YYYY-MM-DD-HH-MM-SS or YYYY-MM-DD-HH-MM-SS-ffffff
    parts = cleaned.split("-")
    if len(parts) >= 6:
        try:
            year, month, day, hour, minute, second = (int(p) for p in parts[:6])
            return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
        except Exception:
            pass

    raise ValueError(f"Unable to parse timestamp: {ts_str!r}")


def sanitize_release_suffix(release_id: str) -> str:
    """Normalize release ID into a safe lowercase hyphenated suffix."""
    return re.sub(r"[^a-z0-9-]", "-", release_id.lower()).strip("-")


def compute_release_hash(release_id: str) -> str:
    """Compute deterministic 8-character hex hash of release_id to prevent naming collisions."""
    return hashlib.sha256(release_id.encode("utf-8")).hexdigest()[:8]


def bounded_label_value(value: str, *, max_length: int = 63) -> str:
    """Keep a generated GCP label value valid while preserving uniqueness."""
    normalized = re.sub(r"[^a-z0-9_-]", "-", value.lower()).strip("-")
    if len(normalized) <= max_length:
        return normalized
    suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return f"{normalized[: max_length - len(suffix) - 1]}-{suffix}"


def release_label_value(release_id: str) -> str:
    """Return the canonical bounded release label used by Terraform and cleanup.

    Always appends the deterministic hash of the exact raw release_id to guarantee unique
    label identity and prevent collisions between release IDs that differ only by case
    or punctuation (e.g. rel_1.0 vs rel.1.0 vs rel-1-0 vs REL_1.0 vs rel_1_0).
    """
    normalized = sanitize_release_suffix(release_id)
    rel_hash = compute_release_hash(release_id)
    prefix = normalized[:54].strip("-")
    if prefix:
        return f"{prefix}-{rel_hash}"
    return f"rel-{rel_hash}"


def _authoritative_inventory_release_id(
    resource: Mapping[str, Any], labels: Mapping[str, str]
) -> str:
    """Resolve the raw release id that is allowed to drive destructive cleanup.

    ``release_id`` is intentionally stored as a bounded, hashed label and is
    not reversible.  An inventory row therefore has to carry the raw id from
    the Terraform ownership manifest (``raw_release_id``); a provider-facing
    ``release_id`` field is accepted only when it proves the same mapping.  A
    label-only row is reportable by the orphan scanner but can never authorize
    deletion.
    """
    label_value = str(labels.get("release_id", "")).strip()
    if not label_value:
        return ""

    candidates = (
        resource.get("raw_release_id"),
        resource.get("release_id"),
    )
    for candidate in candidates:
        raw_id = str(candidate or "").strip()
        if RELEASE_ID_PATTERN.fullmatch(raw_id) and release_label_value(raw_id) == label_value:
            return raw_id
    return ""


def derive_release_tenant_id(release_id: str) -> str:
    """Return the deterministic release-scoped tenant id used when none is supplied.

    The value is ``uuid5(NAMESPACE_URL, "oday-plus:ephemeral-staging:tenant:" +
    release_id)`` over the exact raw release id, in its lowercase 36-character
    form. ``infra/terraform/modules/ephemeral_staging/main.tf`` derives the
    identical value in ``local.tenant_derived`` with ``uuidv5("url", ...)``.
    A blank release id derives no tenant.
    """
    if not release_id.strip():
        return ""
    return str(uuid.uuid5(TENANT_ID_UUID_NAMESPACE, f"{TENANT_ID_UUID_NAME_PREFIX}{release_id}"))


def resolve_tenant_id(release_id: str, tenant_id: str = "") -> str:
    """Return the effective tenant id: the explicit one, else the release-derived one.

    Every layer that needs a tenant (tfvars, planned resources, labels, and the
    immutable-identity check) resolves it here so the Python planner and the
    Terraform module can never disagree about which tenant owns a release.
    """
    explicit = tenant_id.strip()
    if explicit:
        return explicit
    return derive_release_tenant_id(release_id)


def tenant_label_value(tenant_id: str, release_id: str = "") -> str:
    """Return canonical bounded tenant label."""
    clean = resolve_tenant_id(release_id, tenant_id) if release_id else tenant_id.strip()
    return bounded_label_value(clean) if clean else ""


def get_ephemeral_resource_names(
    release_id: str,
    project_id: str = "",
    tenant_id: str = "",
) -> dict[str, str]:
    """Compute collision-free, length-compliant GCP resource names for ephemeral staging."""
    clean = sanitize_release_suffix(release_id)
    rel_hash = compute_release_hash(release_id)

    # Keep this in lockstep with Terraform's trim(substr(..., 0, 13), "-")
    # so release ids ending at the boundary do not create a double hyphen in
    # Python-only inventory names.
    sa_slug = clean[:13].strip("-")
    sa_prefix = f"stg-{sa_slug}-{rel_hash}"

    db_slug_clean = clean.replace("-", "_")
    db_slug = db_slug_clean[:40]
    db_user_slug = db_slug_clean[:36]

    bucket_slug = clean[:12]
    bucket_name = f"stg-{bucket_slug}-{rel_hash}-data-{project_id}" if project_id else f"stg-{bucket_slug}-{rel_hash}-data"

    res_slug = clean[:24]
    name_prefix = f"stg-{res_slug}-{rel_hash}"

    effective_tenant = resolve_tenant_id(release_id, tenant_id)

    return {
        "name_prefix": name_prefix,
        "release_hash": rel_hash,
        "tenant_id": effective_tenant,
        "sa_runtime": f"{sa_prefix}-rt",
        "sa_web": f"{sa_prefix}-web",
        "sa_worker": f"{sa_prefix}-wkr",
        "sa_audit_writer": f"{sa_prefix}-aw",
        "sa_audit_reader": f"{sa_prefix}-ar",
        "database_name": f"stg_{db_slug}_{rel_hash}",
        "database_user": f"stg_{db_user_slug}_{rel_hash}_app",
        "bucket_name": bucket_name,
        "cloud_run_api": f"{name_prefix}-api",
        "cloud_run_web": f"{name_prefix}-web",
        "web_neg": f"{name_prefix}-web-neg",
        "cloud_run_migration_job": f"{name_prefix}-migration",
        "cloud_run_worker_job": f"{name_prefix}-worker",
        "cloud_run_scheduler_job": f"{name_prefix}-scheduler",
        "cloud_run_admin_bootstrap_job": f"{name_prefix}-admin-bootstrap",
        "jobs_topic": f"{name_prefix}-jobs",
        "jobs_dlq_topic": f"{name_prefix}-jobs-dlq",
        "jobs_sub": f"{name_prefix}-jobs",
        "jobs_dlq_sub": f"{name_prefix}-jobs-dlq",
        "secret_db_url": f"{name_prefix}-database-url",
        "secret_cursor_key": f"{name_prefix}-cursor-signing-key",
        "secret_web_session": f"{name_prefix}-web-session",
        "secret_identity_key": f"{name_prefix}-identity-signing-key",
        "secret_admin_initial": f"{name_prefix}-admin-initial",
        "secret_admin_sign_in": f"{name_prefix}-admin-sign-in",
        "scheduler_job": f"{name_prefix}-worker-trigger",
    }


def generate_staging_labels(
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    owner_task_id: str = "",
    tenant_id: str = "",
    ttl_hours: int = DEFAULT_TTL_HOURS,
    created_at: datetime | None = None,
    additional_labels: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Generate the canonical tracking label set for ephemeral staging resources."""
    now = created_at or datetime.now(UTC)
    expires = now + timedelta(hours=ttl_hours)
    release_suffix = release_label_value(release_id)

    digest_clean = manifest_digest.replace("sha256:", "")
    manifest_prefix = digest_clean[:16] if digest_clean else "0" * 16

    effective_tenant = resolve_tenant_id(release_id, tenant_id)
    tenant_label = bounded_label_value(effective_tenant) if effective_tenant else "unassigned"

    labels: dict[str, str] = {
        "app": "oday-plus",
        "environment": "staging",
        "managed_by": "terraform",
        "ephemeral": "true",
        "release_id": release_suffix,
        "tenant": tenant_label,
        "owner_task": bounded_label_value(owner_task_id) if owner_task_id else "unassigned",
        "candidate_sha": candidate_sha[:40].lower(),
        "manifest_digest_prefix": manifest_prefix,
        "created_at": now.strftime("%Y-%m-%d-%H-%M-%S"),
        "expires_at": expires.strftime("%Y-%m-%d-%H-%M-%S"),
    }

    if additional_labels:
        for k, v in additional_labels.items():
            if k not in labels:
                labels[k] = str(v)

    return labels


def validate_staging_config(config: StagingConfig, now: datetime | None = None) -> list[str]:
    """Validate all staging configuration parameters against schema and security rules."""
    errors: list[str] = []

    if not RELEASE_ID_PATTERN.fullmatch(config.release_id):
        errors.append(
            f"Invalid release_id: {config.release_id!r}. Must match {RELEASE_ID_PATTERN.pattern}"
        )

    if not config.owner_task_id or not TASK_ID_PATTERN.fullmatch(config.owner_task_id):
        errors.append(
            f"Invalid owner_task_id: {config.owner_task_id!r}. Must match {TASK_ID_PATTERN.pattern}"
        )

    if config.tenant_id.strip() and not TENANT_ID_PATTERN.fullmatch(config.tenant_id.strip()):
        errors.append(
            f"Invalid tenant_id: {config.tenant_id!r}. Must match {TENANT_ID_PATTERN.pattern}"
        )

    if not CANDIDATE_SHA_PATTERN.fullmatch(config.candidate_sha):
        errors.append(
            f"Invalid candidate_sha: {config.candidate_sha!r}. Must be a 40-character lowercase hex SHA."
        )

    if config.release_profile not in STAGING_RELEASE_PROFILES:
        errors.append(
            f"Invalid release_profile: {config.release_profile!r}. Staging runs only "
            f"{list(STAGING_RELEASE_PROFILES)}."
        )
    if config.audit_worm is not None:
        try:
            expected_audit_worm = staging_audit_worm_inputs(
                config.release_profile, config.project_id, config.audit_worm.get("foundation_sink_uri", ""),
                config.audit_worm.get("recovery_get_role", ""),
            )
            if config.audit_worm != expected_audit_worm:
                errors.append("Staging audit inputs must match the Full Foundation binding.")
        except ValueError as exc:
            errors.append(str(exc))

    if not SHA256_DIGEST_PATTERN.fullmatch(config.manifest_digest):
        errors.append(
            f"Invalid manifest_digest: {config.manifest_digest!r}. Must match sha256:<64 hex>."
        )

    if not IMAGE_DIGEST_PATTERN.fullmatch(config.api_image):
        errors.append(
            f"Invalid api_image: {config.api_image!r}. Must include an immutable @sha256:<64 hex> digest."
        )

    if not IMAGE_DIGEST_PATTERN.fullmatch(config.web_image):
        errors.append(
            f"Invalid web_image: {config.web_image!r}. Must include an immutable @sha256:<64 hex> digest."
        )

    if not IMAGE_DIGEST_PATTERN.fullmatch(config.worker_image):
        errors.append(
            f"Invalid worker_image: {config.worker_image!r}. Must include an immutable @sha256:<64 hex> digest."
        )

    if not IMAGE_DIGEST_PATTERN.fullmatch(config.scheduler_image):
        errors.append(
            f"Invalid scheduler_image: {config.scheduler_image!r}. Must include an immutable @sha256:<64 hex> digest."
        )

    if not (1 <= config.ttl_hours <= MAX_TTL_HOURS):
        errors.append(
            f"Invalid ttl_hours: {config.ttl_hours}. Must be between 1 and {MAX_TTL_HOURS} hours."
        )

    if not PROJECT_ID_PATTERN.fullmatch(config.project_id):
        errors.append(
            f"Invalid project_id: {config.project_id!r}. Must match valid GCP project ID format."
        )

    if not config.cloud_sql_instance_name.strip():
        errors.append("cloud_sql_instance_name must be non-empty.")

    if not config.kms_key_id.strip():
        errors.append("kms_key_id is a required protected staging foundation input.")
    elif config.kms_key_id.strip().lower() in {
        "projects/p/locations/asia-east1/keyrings/r/cryptokeys/k",
        "placeholder",
        "changeme",
    }:
        errors.append("kms_key_id must not use a placeholder foundation value.")

    if not config.deployer_service_account_email.strip():
        errors.append(
            "deployer_service_account_email is a required protected staging foundation input."
        )
    elif not SERVICE_ACCOUNT_EMAIL_PATTERN.fullmatch(config.deployer_service_account_email.strip()):
        errors.append(
            "deployer_service_account_email must be a concrete GCP service account email."
        )

    if config.created_at:
        try:
            created_dt = parse_timestamp(config.created_at)
            now_dt = now or datetime.now(UTC)
            # Future timestamps cannot be used to bypass TTL policy
            if created_dt > now_dt + timedelta(minutes=5):
                errors.append(
                    f"Invalid created_at: {config.created_at!r}. Creation timestamp cannot be in the future (current time: {format_timestamp(now_dt)})."
                )
        except Exception:
            errors.append(f"Invalid created_at: {config.created_at!r}. Must be valid ISO/RFC3339 timestamp.")

    return errors


def generate_tfvars(
    config: StagingConfig,
    created_at: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate Terraform variable mapping for ephemeral staging module."""
    ref_now = now or datetime.now(UTC)
    errors = validate_staging_config(config, now=ref_now)
    if errors:
        raise ValueError(f"Cannot generate tfvars for invalid config: {'; '.join(errors)}")

    if created_at is not None:
        target_created_dt = created_at
    elif config.created_at:
        target_created_dt = parse_timestamp(config.created_at)
    else:
        target_created_dt = ref_now

    tfvars = {
        "project_id": config.project_id,
        "region": config.region,
        "release_id": config.release_id,
        # Never emit an empty tenant_id: the module's `tenant_id` validation only
        # accepts null or a valid identifier, so an empty string would make every
        # default (no --tenant-id) create fail closed before provisioning.
        "tenant_id": resolve_tenant_id(config.release_id, config.tenant_id),
        "candidate_sha": config.candidate_sha,
        "manifest_digest": config.manifest_digest,
        "api_image": config.api_image,
        "web_image": config.web_image,
        "worker_image": config.worker_image,
        "scheduler_image": config.scheduler_image,
        "ttl_hours": config.ttl_hours,
        "created_at": format_timestamp(target_created_dt),
        "owner_task_id": config.owner_task_id,
        "release_profile": config.release_profile,
        "cloud_sql_instance_name": config.cloud_sql_instance_name,
        "cloud_sql_connection_name": config.cloud_sql_connection_name,
        "network_name": config.network_name,
        "subnetwork_name": config.subnetwork_name,
        "kms_key_id": config.kms_key_id,
        "deployer_service_account_email": config.deployer_service_account_email,
        "additional_labels": config.additional_labels,
    }
    # Only present when supplied, so the identity of a release created before
    # this input existed is unchanged.
    if config.cloud_sql_service_account_email:
        tfvars["cloud_sql_service_account_email"] = config.cloud_sql_service_account_email
    if config.restore_rehearsal_ab_service_account_emails:
        tfvars["restore_rehearsal_ab_service_account_emails"] = list(
            config.restore_rehearsal_ab_service_account_emails
        )
    if config.audit_worm is not None:
        tfvars["audit_worm"] = config.audit_worm
    # Always the governed staging console origin (ODP_WEB_BASE_URL); there is
    # no per-run or environment override and no Cloud Run URL fallback.
    tfvars["web_base_url"] = STAGING_WEB_PUBLIC_ORIGIN
    return tfvars


def plan_staging_resources(
    config: StagingConfig,
    created_at: datetime | None = None,
    now: datetime | None = None,
) -> list[StagingResource]:
    """Compute the deterministic list of release-scoped ephemeral resources."""
    ref_now = now or datetime.now(UTC)
    if created_at is not None:
        target_created_dt = created_at
    elif config.created_at:
        target_created_dt = parse_timestamp(config.created_at)
    else:
        target_created_dt = ref_now
    expires = target_created_dt + timedelta(hours=config.ttl_hours)
    labels = generate_staging_labels(
        release_id=config.release_id,
        candidate_sha=config.candidate_sha,
        manifest_digest=config.manifest_digest,
        owner_task_id=config.owner_task_id,
        tenant_id=config.tenant_id,
        ttl_hours=config.ttl_hours,
        created_at=target_created_dt,
        additional_labels=config.additional_labels,
    )

    names = get_ephemeral_resource_names(config.release_id, config.project_id, tenant_id=config.tenant_id)
    created_iso = format_timestamp(target_created_dt)
    expires_iso = format_timestamp(expires)

    return [
        StagingResource(
            resource_type="google_sql_database",
            resource_name=names["database_name"],
            resource_id=f"projects/{config.project_id}/instances/{config.cloud_sql_instance_name}/databases/{names['database_name']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_sql_user",
            resource_name=names["database_user"],
            resource_id=f"projects/{config.project_id}/instances/{config.cloud_sql_instance_name}/users/{names['database_user']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_secret_manager_secret",
            resource_name=names["secret_db_url"],
            resource_id=f"projects/{config.project_id}/secrets/{names['secret_db_url']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_secret_manager_secret",
            resource_name=names["secret_cursor_key"],
            resource_id=f"projects/{config.project_id}/secrets/{names['secret_cursor_key']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_secret_manager_secret",
            resource_name=names["secret_web_session"],
            resource_id=f"projects/{config.project_id}/secrets/{names['secret_web_session']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_secret_manager_secret",
            resource_name=names["secret_identity_key"],
            resource_id=f"projects/{config.project_id}/secrets/{names['secret_identity_key']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        *(
            StagingResource(
                resource_type="google_secret_manager_secret",
                resource_name=names[key],
                resource_id=f"projects/{config.project_id}/secrets/{names[key]}",
                release_id=config.release_id,
                labels=labels,
                created_at=created_iso,
                expires_at=expires_iso,
            )
            for key in ("secret_admin_initial", "secret_admin_sign_in")
        ),
        StagingResource(
            resource_type="google_storage_bucket",
            resource_name=names["bucket_name"],
            resource_id=f"gs://{names['bucket_name']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        *(
            StagingResource(
                resource_type="google_service_account",
                resource_name=names[key],
                resource_id=f"projects/{config.project_id}/serviceAccounts/{names[key]}@{config.project_id}.iam.gserviceaccount.com",
                release_id=config.release_id,
                labels=labels,
                created_at=created_iso,
                expires_at=expires_iso,
            )
            for key in (
                "sa_runtime", "sa_web", "sa_worker",
                *(("sa_audit_writer", "sa_audit_reader") if config.audit_worm is not None else ()),
            )
        ),
        StagingResource(
            resource_type="google_pubsub_topic",
            resource_name=names["jobs_topic"],
            resource_id=f"projects/{config.project_id}/topics/{names['jobs_topic']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_pubsub_topic",
            resource_name=names["jobs_dlq_topic"],
            resource_id=f"projects/{config.project_id}/topics/{names['jobs_dlq_topic']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_pubsub_subscription",
            resource_name=names["jobs_sub"],
            resource_id=f"projects/{config.project_id}/subscriptions/{names['jobs_sub']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_pubsub_subscription",
            resource_name=names["jobs_dlq_sub"],
            resource_id=f"projects/{config.project_id}/subscriptions/{names['jobs_dlq_sub']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_service",
            resource_name=names["cloud_run_api"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/services/{names['cloud_run_api']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_service",
            resource_name=names["cloud_run_web"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/services/{names['cloud_run_web']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_job",
            resource_name=names["cloud_run_migration_job"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/jobs/{names['cloud_run_migration_job']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_job",
            resource_name=names["cloud_run_worker_job"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/jobs/{names['cloud_run_worker_job']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_job",
            resource_name=names["cloud_run_scheduler_job"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/jobs/{names['cloud_run_scheduler_job']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_run_v2_job",
            resource_name=names["cloud_run_admin_bootstrap_job"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/jobs/{names['cloud_run_admin_bootstrap_job']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
        StagingResource(
            resource_type="google_cloud_scheduler_job",
            resource_name=names["scheduler_job"],
            resource_id=f"projects/{config.project_id}/locations/{config.region}/jobs/{names['scheduler_job']}",
            release_id=config.release_id,
            labels=labels,
            created_at=created_iso,
            expires_at=expires_iso,
        ),
    ]


def _terraform_state_paths(
    release_id: str,
    state_dir: Path,
) -> tuple[Path, Path, Path]:
    """Return stable per-release state, variables, and inventory paths.

    Resolves accurately whether release_id is provided as a raw identifier
    or as an already-encoded release label.
    """
    state_path_root = state_dir.expanduser().resolve()
    clean_id = release_id.strip()

    # 1. Direct file stem match (e.g. if clean_id is already a stem/label)
    direct_state = state_path_root / f"{clean_id}.tfstate"
    direct_vars = state_path_root / f"{clean_id}.tfvars.json"
    if direct_state.is_file() or direct_vars.is_file():
        return (
            direct_state,
            direct_vars,
            state_path_root / f"{clean_id}.inventory.json",
        )

    # 2. Canonical stem computed from raw release_id
    suffix = sanitize_release_suffix(clean_id)
    release_hash = compute_release_hash(clean_id)
    stem = f"{suffix[:48]}-{release_hash}"
    stem_state = state_path_root / f"{stem}.tfstate"
    stem_vars = state_path_root / f"{stem}.tfvars.json"
    if stem_state.is_file() or stem_vars.is_file():
        return (
            stem_state,
            stem_vars,
            state_path_root / f"{stem}.inventory.json",
        )

    # 3. Check existing tfvars files for matching raw release_id or release_label
    target_label = release_label_value(clean_id)
    if state_path_root.is_dir():
        for tfvars_file in sorted(state_path_root.glob("*.tfvars.json")):
            try:
                data = json.loads(tfvars_file.read_text(encoding="utf-8"))
                rel = str(data.get("release_id", "")).strip()
                if rel and (
                    rel == clean_id
                    or rel == target_label
                    or release_label_value(rel) == clean_id
                    or release_label_value(rel) == target_label
                ):
                    base_stem = tfvars_file.name[:-len(".tfvars.json")]
                    return (
                        state_path_root / f"{base_stem}.tfstate",
                        tfvars_file,
                        state_path_root / f"{base_stem}.inventory.json",
                    )
            except Exception:
                continue

    # Default to computed stem
    return (
        state_path_root / f"{stem}.tfstate",
        state_path_root / f"{stem}.tfvars.json",
        state_path_root / f"{stem}.inventory.json",
    )


def _lifecycle_state_path(release_id: str, state_dir: Path) -> Path:
    """Return the release-scoped lifecycle marker beside Terraform state."""

    state_path, _, _ = _terraform_state_paths(release_id, state_dir.expanduser().resolve())
    return state_path.with_suffix(".lifecycle.json")


def _write_lifecycle_state(
    release_id: str,
    state_dir: Path,
    *,
    status: str,
    identity: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
    snapshot_import: Mapping[str, Any] | None = None,
) -> Path:
    """Persist a secret-free, release-scoped state-machine checkpoint."""

    path = _lifecycle_state_path(release_id, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": LIFECYCLE_STATE_VERSION,
        "release_id": release_id,
        "status": status,
        "updated_at": format_timestamp(datetime.now(UTC)),
        "secret_values_redacted": True,
    }
    if identity:
        payload["identity"] = {
            key: str(identity[key])
            for key in (
                "release_id",
                "project_id",
                "region",
                "tenant_id",
                "candidate_sha",
                "manifest_digest",
                "api_image",
                "web_image",
                "worker_image",
                "scheduler_image",
                "created_at",
                "owner_task_id",
            )
            if key in identity
        }
    if outputs:
        # Terraform outputs are validated before this writer is called. Keep
        # the complete output object because endpoint/job/identity authority is
        # needed by the next lifecycle stage; outputs contain no secret values.
        payload["outputs"] = dict(outputs)
    if snapshot_import is not None:
        payload["snapshot_import"] = dict(snapshot_import)
    # An interrupted import checkpoint must remain entirely readable.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            json.dump(payload, temporary, indent=2, sort_keys=True)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return path


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object without turning malformed state into an empty state."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _load_admitted_staging_manifest(
    path: Path | None,
    *,
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    release_profile: str,
    dry_run: bool,
    action: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    requires_manifest = not dry_run and release_profile == "full"
    if path is None:
        if requires_manifest:
            return None, [f"Full staging {action} requires its admitted manifest."]
        return None, []

    manifest, errors = load_manifest(
        path, expected_candidate_sha=candidate_sha, expected_digest=manifest_digest,
    )
    if errors or manifest is None:
        return None, [f"Admitted manifest: {error}" for error in errors]
    if manifest.get("release_id") != release_id:
        return None, ["Admitted manifest release_id does not match the staging release_id."]
    if manifest_release_profile(manifest) != release_profile:
        return None, ["Admitted manifest profile does not match the staging release profile."]
    # New Full provisioning consumes the frozen snapshot. Verification also
    # examines already-created sources-off releases and their provider proof.
    if action == "creation" and requires_manifest and not manifest.get("data_snapshot"):
        return None, ["Full staging requires a frozen snapshot in the admitted manifest."]
    return manifest, []


def _terraform_output_values(
    *,
    module_dir: Path,
    terraform_bin: str,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Read Terraform's current release outputs, refusing missing/secret values."""

    command = [
        terraform_bin,
        f"-chdir={module_dir}",
        "output",
        "-json",
    ]
    if state_path is not None:
        command.append(f"-state={state_path}")
    process = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    if process.returncode != 0:
        stderr_lines = [line for line in process.stderr.splitlines() if line.strip()]
        detail = " ".join(stderr_lines[-8:]) if stderr_lines else "no diagnostic output"
        raise RuntimeError(
            f"terraform output failed (exit {process.returncode}): {detail}"
        )
    try:
        raw = json.loads(process.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("terraform output did not return a JSON object") from exc
    if not isinstance(raw, dict):
        raise RuntimeError("terraform output did not return an output mapping")

    values: dict[str, Any] = {}
    for name, entry in raw.items():
        if not isinstance(entry, Mapping) or "value" not in entry:
            raise RuntimeError(f"terraform output {name!r} is missing its value")
        if entry.get("sensitive") is True:
            raise RuntimeError(f"terraform output {name!r} is sensitive and cannot be handed off")
        values[str(name)] = entry["value"]
    return values


def _terraform_backend_arguments(
    *,
    backend_bucket: str,
    backend_prefix: str,
) -> list[str]:
    """Return validated GCS backend init arguments for one release key."""

    bucket = backend_bucket.strip()
    prefix = backend_prefix.strip().strip("/")
    if not bucket or not prefix:
        raise ValueError(
            "Terraform GCS backend requires both a protected bucket and a release-scoped prefix"
        )
    if any(value in bucket or value in prefix for value in ("*", "?", "[", "]", "..")):
        raise ValueError("Terraform GCS backend bucket/prefix must not contain wildcards or traversal")
    if bucket.startswith("gs://") or "/" in bucket:
        raise ValueError("Terraform GCS backend bucket must be a bucket name, not a URI or path")
    return [f"-backend-config=bucket={bucket}", f"-backend-config=prefix={prefix}"]


def _validate_backend_prefix_for_release(backend_prefix: str, release_id: str) -> None:
    """Require the durable state key to terminate in this exact release id."""

    prefix = backend_prefix.strip().strip("/")
    final_segment = prefix.rsplit("/", 1)[-1] if prefix else ""
    if final_segment not in {release_id.strip(), release_label_value(release_id)}:
        raise ValueError(
            "Terraform GCS backend prefix must terminate in the exact release_id or its canonical label"
        )


def _terraform_state_pull(
    *,
    module_dir: Path,
    terraform_bin: str,
    allow_missing: bool = False,
) -> dict[str, Any] | None:
    """Read the durable backend state without printing its sensitive payload."""

    process = subprocess.run(
        [terraform_bin, f"-chdir={module_dir}", "state", "pull"],
        check=False,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    if process.returncode != 0:
        stderr_lines = [line for line in process.stderr.splitlines() if line.strip()]
        detail = " ".join(stderr_lines[-8:]) if stderr_lines else "no diagnostic output"
        if allow_missing:
            normalized = detail.lower()
            empty_state_markers = (
                "no state file was found",
                "state file was not found",
                "state file does not exist",
                "no state exists",
                "state does not exist",
                "state not found",
                "state was not found",
                "remote state is empty",
                "state is empty",
            )
            if any(marker in normalized for marker in empty_state_markers):
                return None
        raise RuntimeError(f"terraform state pull failed (exit {process.returncode}): {detail}")
    try:
        state = json.loads(process.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Terraform durable state pull did not return a JSON object") from exc
    if not isinstance(state, Mapping):
        raise RuntimeError("Terraform durable state pull did not return a state mapping")
    if not state.get("resources"):
        if allow_missing:
            return None
        raise RuntimeError("Terraform durable state pull returned no managed resources")
    return dict(state)


def _staging_admin_account_errors(account: Any, *, release_id: str) -> list[str]:
    """The sign-in account handoff names only this release's own secrets.

    Values never cross the output handoff: it carries the username and the
    pinned Secret Manager versions, which must be the two secrets this
    release's Terraform names, so another release's (or a shared) secret can
    never be read in their place.
    """

    if not isinstance(account, Mapping):
        return ["Terraform staging_admin_account output is not a readable mapping."]
    errors: list[str] = []
    if not STAGING_ADMIN_USERNAME_PATTERN.fullmatch(str(account.get("username") or "")):
        errors.append("Terraform staging_admin_account username is not a valid account username.")
    names = get_ephemeral_resource_names(release_id)
    for kind, key in (("initial", "secret_admin_initial"), ("sign_in", "secret_admin_sign_in")):
        if str(account.get(f"{kind}_secret") or "") != names[key]:
            errors.append(f"Terraform staging_admin_account {kind}_secret is not this release's {names[key]}.")
        if not re.fullmatch(r"[1-9][0-9]*", str(account.get(f"{kind}_version") or "")):
            errors.append(f"Terraform staging_admin_account {kind}_version is not a pinned secret version.")
    return errors


def validate_staging_outputs(
    outputs: Mapping[str, Any] | None,
    *,
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    project_id: str,
    worker_image: str = "",
    scheduler_image: str = "",
) -> list[str]:
    """Validate the immutable Terraform output handoff used by live staging."""

    errors: list[str] = []
    if not isinstance(outputs, Mapping):
        return [
            "Live staging requires the release-scoped Terraform output handoff; "
            "missing outputs cannot be replaced by static environment variables."
        ]
    missing = [name for name in REQUIRED_STAGING_OUTPUTS if name not in outputs]
    if missing:
        errors.append(
            "Terraform output handoff is incomplete; missing release-scoped output(s): "
            + ", ".join(missing)
        )

    if str(outputs.get("release_id", "")).strip() != release_id:
        errors.append("Terraform release_id output does not match the immutable release handoff.")
    if outputs.get("staging_audit_worm") and outputs["staging_audit_worm"] != _staging_audit_runtime_env(
        release_id, project_id,
    ):
        errors.append("Terraform audit sink and identities must be scoped to this release.")
    for name in ("created_at", "expires_at"):
        value = str(outputs.get(name, "")).strip()
        if value:
            try:
                parse_timestamp(value)
            except ValueError:
                errors.append(f"Terraform {name} output is not a valid RFC3339 timestamp.")
    created_value = str(outputs.get("created_at", "")).strip()
    expires_value = str(outputs.get("expires_at", "")).strip()
    if created_value and expires_value:
        try:
            if parse_timestamp(expires_value) < parse_timestamp(created_value):
                errors.append("Terraform expires_at output precedes created_at.")
        except ValueError:
            pass
    if str(outputs.get("staging_tenant_id", "")).strip() == "":
        errors.append("Terraform staging_tenant_id output is empty.")
    for name in (
        "staging_api_uri",
        "staging_web_uri",
        "staging_api_service_name",
        "staging_web_service_name",
        "staging_web_network_endpoint_group",
        "staging_database_name",
        "staging_database_user",
        "staging_data_bucket",
        "staging_runtime_service_account",
        "staging_web_service_account",
        "staging_worker_service_account",
        "staging_migration_job_name",
        "staging_worker_job_name",
        "staging_scheduler_job_name",
        "staging_scheduler_trigger_name",
        "staging_cloud_sql_instance",
    ):
        if not str(outputs.get(name, "")).strip():
            errors.append(f"Terraform {name} output is empty.")
    expected_bootstrap_job = get_ephemeral_resource_names(release_id)["cloud_run_admin_bootstrap_job"]
    if outputs.get("staging_admin_bootstrap_job_name") != expected_bootstrap_job:
        errors.append("Terraform staging_admin_bootstrap_job_name is not this release's bootstrap job.")
    if "staging_admin_account" in outputs:
        errors.extend(_staging_admin_account_errors(outputs["staging_admin_account"], release_id=release_id))

    for name in ("staging_api_uri", "staging_web_uri"):
        if str(outputs.get(name, "")).strip() and not str(outputs[name]).startswith("https://"):
            errors.append(f"Terraform {name} must be an HTTPS release-scoped endpoint.")

    for name in (
        "staging_runtime_service_account",
        "staging_web_service_account",
        "staging_worker_service_account",
    ):
        value = str(outputs.get(name, "")).strip()
        if value and not SERVICE_ACCOUNT_EMAIL_PATTERN.fullmatch(value):
            errors.append(f"Terraform {name} is not a concrete service account email.")

    labels = outputs.get("resource_labels")
    if not isinstance(labels, Mapping):
        errors.append("Terraform resource_labels output is not a readable mapping.")
    else:
        expected_prefix = manifest_digest.removeprefix("sha256:")[:16]
        if labels.get("release_id") != release_label_value(release_id):
            errors.append("Terraform resource_labels release_id is not bound to the raw release_id.")
        if labels.get("candidate_sha") != candidate_sha:
            errors.append("Terraform resource_labels candidate_sha is not bound to the release SHA.")
        if labels.get("manifest_digest_prefix") != expected_prefix:
            errors.append("Terraform resource_labels manifest digest is not bound to the manifest.")
        if labels.get("environment") != "staging" or labels.get("ephemeral") != "true":
            errors.append("Terraform resource_labels do not prove ephemeral staging ownership.")

    if str(outputs.get("staging_api_image", "")).strip() == "":
        errors.append("Terraform staging_api_image output is empty.")
    expected_images = {
        "staging_api_image": "api_image",
        "staging_web_image": "web_image",
        "staging_worker_image": "worker_image",
        "staging_scheduler_image": "scheduler_image",
    }
    supplied_images = {
        "api_image": "",
        "web_image": "",
        "worker_image": worker_image,
        "scheduler_image": scheduler_image,
    }
    for output_name, input_name in expected_images.items():
        output_image = str(outputs.get(output_name, "")).strip()
        supplied = supplied_images[input_name].strip()
        if supplied and output_image != supplied:
            errors.append(
                f"Terraform {output_name} does not match the immutable {input_name} handoff."
            )
        if output_image and not IMAGE_DIGEST_PATTERN.fullmatch(output_image):
            errors.append(f"Terraform {output_name} is not an immutable image digest reference.")

    ownership = outputs.get("ownership_manifest")
    if not isinstance(ownership, Mapping):
        errors.append("Terraform ownership_manifest output is missing or unreadable.")
    else:
        resources = ownership.get("resources")
        if not isinstance(resources, Mapping) or not resources:
            errors.append("Terraform ownership_manifest has no release-scoped resources.")

    output_project = str(outputs.get("staging_project_id", project_id)).strip()
    if not output_project:
        errors.append("Terraform staging_project_id output is empty.")
    if output_project and output_project != project_id:
        errors.append("Terraform staging project output does not match the release foundation project.")
    return errors


def _run_terraform(
    *,
    module_dir: Path,
    terraform_bin: str,
    arguments: Sequence[str],
) -> None:
    """Run one non-interactive Terraform command without exposing stdout secrets."""
    command = [terraform_bin, f"-chdir={module_dir}", *arguments]
    process = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    if process.returncode == 0:
        return

    # Terraform can echo variable values in diagnostics. Keep only a bounded
    # stderr tail and never include stdout in an operations receipt.
    stderr_lines = [line for line in process.stderr.splitlines() if line.strip()]
    detail = " ".join(stderr_lines[-8:]) if stderr_lines else "no diagnostic output"
    raise RuntimeError(f"terraform {' '.join(arguments[:2])} failed (exit {process.returncode}): {detail}")


def validate_immutable_release_identity(
    config: StagingConfig,
    state_dir: Path,
) -> list[str]:
    """Validate that config matches immutable release identity if release was already provisioned.

    In accordance with Rollout Plan §5.2:
    Once a manifest enters staging it must not be rewritten. Any change to candidate commit SHA,
    manifest digest, container images, or target project requires a new release_id.
    """
    state_path_root = state_dir.expanduser().resolve()
    if not state_path_root.is_dir():
        return []

    state_path, tfvars_path, inventory_path = _terraform_state_paths(config.release_id, state_path_root)
    errors: list[str] = []

    # Fail closed: if terraform state exists but neither identity sidecar is
    # present, the release identity cannot be verified.  Returning an empty
    # error list here would let make_terraform_creation_executor write new
    # tfvars/inventory and apply against the orphan state, potentially mutating
    # resources whose candidate/manifest/project/tenant/created_at are unknown.
    if state_path.is_file() and not tfvars_path.is_file() and not inventory_path.is_file():
        return [
            f"{UNVERIFIABLE_STATE_PREFIX}: terraform state file {state_path.name} exists for "
            f"release {config.release_id!r} but neither tfvars nor inventory sidecars are present. "
            "The identity of the existing release cannot be verified; a new release_id is required "
            "or the orphan state must be inspected and removed by an operator."
        ]

    # Fail closed: tfstate + inventory but no tfvars means the authoritative
    # identity sidecar is missing.  The inventory alone only carries label
    # prefixes (e.g. manifest_digest_prefix) and cannot prove the full identity
    # (project, full manifest, images, tenant, created_at).  A creation executor
    # could write new tfvars and apply against unverifiable state.
    if state_path.is_file() and not tfvars_path.is_file() and inventory_path.is_file():
        return [
            f"{UNVERIFIABLE_STATE_PREFIX}: terraform state file {state_path.name} exists for "
            f"release {config.release_id!r} with inventory but without the authoritative tfvars "
            "sidecar. Inventory labels alone cannot prove project, full manifest digest, images, "
            "tenant, or created_at; a new release_id is required or the orphan state must be "
            "inspected and restored by an operator."
        ]

    # Fail closed: tfstate + tfvars but no inventory means the release-scoped
    # ownership manifest is gone. cleanup_ephemeral_staging and scan_orphans both
    # read that manifest to enumerate what the release owns, so applying here
    # would extend a release that can no longer be safely deleted.
    if state_path.is_file() and tfvars_path.is_file() and not inventory_path.is_file():
        return [
            f"{UNVERIFIABLE_STATE_PREFIX}: terraform state file {state_path.name} exists for "
            f"release {config.release_id!r} with tfvars but without the release-scoped inventory "
            "manifest. The provisioned resource set cannot be enumerated, so neither an apply nor "
            "a cleanup may run; an operator must restore or remove the state."
        ]

    if tfvars_path.is_file():
        try:
            prev_vars = json.loads(tfvars_path.read_text(encoding="utf-8"))
            if isinstance(prev_vars, dict):
                # Completeness first. Without the full bundle the per-field
                # comparisons below prove nothing, because each one is a no-op
                # when the stored side is missing.
                missing_fields = [
                    field
                    for field in IMMUTABLE_RELEASE_IDENTITY_FIELDS
                    if not str(prev_vars.get(field, "")).strip()
                ]
                if missing_fields:
                    errors.append(
                        f"{UNVERIFIABLE_STATE_PREFIX}: tfvars file {tfvars_path.name} for release "
                        f"{config.release_id!r} is missing the immutable identity field(s) "
                        f"{', '.join(missing_fields)}. A partial bundle cannot prove what the "
                        "existing release is; the state is preserved and this rerun is rejected."
                    )

                # The sidecar resolved for this release must actually belong to
                # it. _terraform_state_paths can land on a stem by file-name
                # match, so the stored release_id is the only proof of ownership.
                prev_release = str(prev_vars.get("release_id", "")).strip()
                if prev_release and release_label_value(prev_release) != release_label_value(config.release_id):
                    errors.append(
                        f"Existing release state for {config.release_id!r} was provisioned for a "
                        f"different release_id {prev_release!r}; rerun against another release's "
                        "state is rejected."
                    )

                prev_region = str(prev_vars.get("region", "")).strip()
                if prev_region and config.region.strip() != prev_region:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable region {prev_region!r}; "
                        f"rerun with region {config.region.strip()!r} is rejected."
                    )

                prev_owner_task = str(prev_vars.get("owner_task_id", "")).strip()
                if prev_owner_task and config.owner_task_id.strip() != prev_owner_task:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable owner_task_id "
                        f"{prev_owner_task!r}; rerun with owner_task_id {config.owner_task_id.strip()!r} is rejected."
                    )

                prev_candidate = str(prev_vars.get("candidate_sha", "")).strip().lower()
                if prev_candidate and config.candidate_sha.strip().lower() != prev_candidate:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable candidate_sha {prev_candidate!r}; "
                        f"rerun with candidate_sha {config.candidate_sha.strip().lower()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for code/candidate changes."
                    )

                prev_manifest = str(prev_vars.get("manifest_digest", "")).strip()
                if prev_manifest and config.manifest_digest.strip() != prev_manifest:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable manifest_digest {prev_manifest!r}; "
                        f"rerun with manifest_digest {config.manifest_digest.strip()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for manifest changes."
                    )

                prev_api = str(prev_vars.get("api_image", "")).strip()
                if prev_api and config.api_image.strip() != prev_api:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable api_image {prev_api!r}; "
                        f"rerun with api_image {config.api_image.strip()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for image changes."
                    )

                prev_web = str(prev_vars.get("web_image", "")).strip()
                if prev_web and config.web_image.strip() != prev_web:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable web_image {prev_web!r}; "
                        f"rerun with web_image {config.web_image.strip()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for image changes."
                    )

                prev_worker = str(prev_vars.get("worker_image", "")).strip()
                if prev_worker and config.worker_image.strip() != prev_worker:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable worker_image {prev_worker!r}; "
                        f"rerun with worker_image {config.worker_image.strip()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for image changes."
                    )

                prev_scheduler = str(prev_vars.get("scheduler_image", "")).strip()
                if prev_scheduler and config.scheduler_image.strip() != prev_scheduler:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable scheduler_image {prev_scheduler!r}; "
                        f"rerun with scheduler_image {config.scheduler_image.strip()!r} is rejected. "
                        "Rollout plan §5.2 requires a new release_id for image changes."
                    )

                prev_project = str(prev_vars.get("project_id", "")).strip()
                if prev_project and config.project_id.strip() != prev_project:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has project_id {prev_project!r}; "
                        f"rerun with project_id {config.project_id.strip()!r} is rejected."
                    )
                if prev_vars.get("audit_worm") != config.audit_worm:
                    errors.append("Existing release state has a different immutable audit sink binding.")

                # Compare the resolved tenant, not the raw input: a rerun that
                # supplies an explicit tenant after a release was created with the
                # derived one is still a tenant change and must be rejected.
                prev_tenant = str(prev_vars.get("tenant_id", "")).strip()
                current_tenant = resolve_tenant_id(config.release_id, config.tenant_id)
                if prev_tenant and current_tenant and current_tenant != prev_tenant:
                    errors.append(
                        f"Existing release state for {config.release_id!r} has immutable tenant_id {prev_tenant!r}; "
                        f"rerun with tenant_id {current_tenant!r} is rejected."
                    )

                prev_created = str(prev_vars.get("created_at", "")).strip()
                if prev_created and config.created_at:
                    if parse_timestamp(config.created_at) != parse_timestamp(prev_created):
                        errors.append(
                            f"Existing release state for {config.release_id!r} has authoritative created_at {prev_created!r}; "
                            f"rerun with created_at {config.created_at!r} is rejected."
                        )
            else:
                errors.append(
                    f"{UNVERIFIABLE_STATE_PREFIX}: tfvars file {tfvars_path.name} for release "
                    f"{config.release_id!r} is not a JSON object, so the immutable identity of the "
                    "existing release cannot be verified."
                )
        except Exception as exc:
            # Never fall through to an empty error list here. A swallowed parse or
            # read error reads as "no existing release", which lets an apply run
            # against live state and lets the failure path destroy it.
            errors.append(
                f"{UNVERIFIABLE_STATE_PREFIX}: tfvars file {tfvars_path.name} for release "
                f"{config.release_id!r} could not be read or parsed ({type(exc).__name__}: {exc}); "
                "the existing release is preserved and this rerun is rejected."
            )

    if inventory_path.is_file():
        try:
            prev_inv = json.loads(inventory_path.read_text(encoding="utf-8"))
            if isinstance(prev_inv, list) and prev_inv:
                # Every inventory member must be a dict with readable labels;
                # a single unreadable row makes the whole release unverifiable.
                for idx, inv_row in enumerate(prev_inv):
                    if not isinstance(inv_row, dict):
                        errors.append(
                            f"{UNVERIFIABLE_STATE_PREFIX}: inventory file {inventory_path.name} for release "
                            f"{config.release_id!r} has a non-dict entry at index {idx}."
                        )
                        continue
                    inv_labels = inv_row.get("labels", {})
                    if not isinstance(inv_labels, dict):
                        errors.append(
                            f"{UNVERIFIABLE_STATE_PREFIX}: inventory file {inventory_path.name} for release "
                            f"{config.release_id!r} has no readable ownership labels at index {idx}."
                        )
                        continue

                    # The same full-ownership proof cleanup requires. A row that
                    # cannot be proven to belong to this release makes the whole
                    # manifest unusable as an identity record. The per-field
                    # comparisons below still run, so a mismatch is reported with
                    # its specific cause as well.
                    if not is_staging_ephemeral_resource(inv_labels, config.release_id):
                        errors.append(
                            f"{UNVERIFIABLE_STATE_PREFIX}: inventory file {inventory_path.name} for release "
                            f"{config.release_id!r} has an entry at index {idx} whose labels do not prove "
                            "full release-scoped ownership (release_id, app, environment, managed_by, "
                            "ephemeral, candidate_sha, manifest_digest_prefix, owner_task, created_at, "
                            "expires_at)."
                        )

                    # candidate_sha: must match across every member
                    inv_candidate = str(inv_labels.get("candidate_sha", "")).strip().lower()
                    if inv_candidate and config.candidate_sha.strip().lower() != inv_candidate:
                        msg = (
                            f"Existing release inventory for {config.release_id!r} has immutable candidate_sha {inv_candidate!r} "
                            f"at index {idx}; rerun with candidate_sha {config.candidate_sha.strip().lower()!r} is rejected. "
                            "Rollout plan §5.2 requires a new release_id for code/candidate changes."
                        )
                        if msg not in errors:
                            errors.append(msg)

                    # manifest_digest_prefix: must match across every member
                    inv_manifest_prefix = str(inv_labels.get("manifest_digest_prefix", "")).strip().lower()
                    clean_manifest_prefix = config.manifest_digest.replace("sha256:", "")[:16].lower()
                    if inv_manifest_prefix and clean_manifest_prefix != inv_manifest_prefix:
                        msg = (
                            f"Existing release inventory for {config.release_id!r} has immutable manifest_digest_prefix {inv_manifest_prefix!r} "
                            f"at index {idx}; rerun with manifest_digest {config.manifest_digest.strip()!r} is rejected. "
                            "Rollout plan §5.2 requires a new release_id for manifest changes."
                        )
                        if msg not in errors:
                            errors.append(msg)

                    # tenant: the inventory records the bounded tenant label; the
                    # current config must resolve to the same label value.
                    inv_tenant_label = str(inv_labels.get("tenant", "")).strip()
                    current_tenant = resolve_tenant_id(config.release_id, config.tenant_id)
                    current_tenant_label = bounded_label_value(current_tenant) if current_tenant else "unassigned"
                    if inv_tenant_label and current_tenant_label and inv_tenant_label != current_tenant_label:
                        msg = (
                            f"Existing release inventory for {config.release_id!r} has immutable tenant label {inv_tenant_label!r} "
                            f"at index {idx}; rerun with tenant label {current_tenant_label!r} is rejected."
                        )
                        if msg not in errors:
                            errors.append(msg)

                    # created_at: the authoritative creation timestamp must not shift
                    inv_created = str(inv_labels.get("created_at", "")).strip()
                    if inv_created and config.created_at:
                        try:
                            if parse_timestamp(config.created_at) != parse_timestamp(inv_created):
                                msg = (
                                    f"Existing release inventory for {config.release_id!r} has authoritative created_at {inv_created!r} "
                                    f"at index {idx}; rerun with created_at {config.created_at!r} is rejected."
                                )
                                if msg not in errors:
                                    errors.append(msg)
                        except ValueError:
                            pass  # Unparseable label timestamps are already caught by label checks
            else:
                errors.append(
                    f"{UNVERIFIABLE_STATE_PREFIX}: inventory file {inventory_path.name} for release "
                    f"{config.release_id!r} is not a non-empty JSON array of resource records."
                )
        except Exception as exc:
            errors.append(
                f"{UNVERIFIABLE_STATE_PREFIX}: inventory file {inventory_path.name} for release "
                f"{config.release_id!r} could not be read or parsed ({type(exc).__name__}: {exc}); "
                "the existing release is preserved and this rerun is rejected."
            )

    return errors


def make_terraform_creation_executor(
    *,
    module_dir: Path = DEFAULT_EPHEMERAL_MODULE_DIR,
    state_dir: Path = DEFAULT_EPHEMERAL_STATE_DIR,
    terraform_bin: str = "terraform",
    initialize: bool = True,
    outputs_path: Path | None = None,
    backend_bucket: str = "",
    backend_prefix: str = "",
    gcloud_bin: str = "gcloud",
    admitted_snapshot: Mapping[str, Any] | None = None,
    recovery_bundle_uri: str = "",
    run_attempt: str = "",
) -> Callable[[StagingConfig, Sequence[StagingResource]], Mapping[str, Any]]:
    """Build the live create executor used by the CLI.

    Terraform state and tfvars are isolated by release id. The planned
    ``created_at`` is persisted into tfvars before apply, so a subsequent
    apply uses the same timestamp rather than refreshing the TTL.

    The API refuses to start against an unmigrated database and Terraform
    waits for every service revision to become ready, so the release
    migration job is applied and executed before the rest of the stack.
    """
    module_path = module_dir.expanduser().resolve()
    state_path_root = state_dir.expanduser().resolve()
    backend_args = _terraform_backend_arguments(
        backend_bucket=backend_bucket,
        backend_prefix=backend_prefix,
    ) if backend_bucket or backend_prefix else []
    remote_backend = bool(backend_args)

    def execute(config: StagingConfig, resources: Sequence[StagingResource]) -> Mapping[str, Any]:
        if not module_path.is_dir():
            raise RuntimeError(f"Terraform module directory does not exist: {module_path}")
        if not resources:
            raise RuntimeError("Terraform create received an empty resource plan")
        if admitted_snapshot is not None and config.region != "asia-east1":
            raise ReleaseIdentityConflict("Staging snapshot import must preserve the Taiwan residency scope")
        if admitted_snapshot is not None and not config.cloud_sql_service_account_email:
            raise ReleaseIdentityConflict("Staging snapshot import requires the protected Cloud SQL bucket access binding")
        if remote_backend:
            _validate_backend_prefix_for_release(backend_prefix, config.release_id)
        if remote_backend and admitted_snapshot is not None:
            try:
                _validate_recovery_bundle_location(config.release_id, recovery_bundle_uri, run_attempt)
            except ValueError as exc:
                raise ReleaseIdentityConflict(str(exc)) from exc
            if recovery_bundle_uri.split("/", 3)[2] == backend_bucket:
                raise ReleaseIdentityConflict("Snapshot checkpoint recovery must stay outside the Terraform state bucket")

        # A GCS backend is the recovery authority. Initialize and inspect it
        # before writing local sidecars: a fresh runner must never overwrite an
        # existing release whose local recovery bundle was lost, and stale local
        # sidecars must never masquerade as an empty remote state.
        remote_state: dict[str, Any] | None = None
        initialized = False
        if remote_backend and initialize:
            try:
                _run_terraform(
                    module_dir=module_path,
                    terraform_bin=terraform_bin,
                    arguments=["init", "-input=false", "-upgrade=false", *backend_args],
                )
            except RuntimeError as exc:
                raise ReleaseStateUnverifiable(
                    f"Existing release state for {config.release_id!r} is unavailable: "
                    f"{UNVERIFIABLE_STATE_PREFIX}: durable Terraform backend initialization "
                    f"failed ({exc}). No apply or failure-path cleanup is permitted."
                ) from exc
            initialized = True

        state_path_root.mkdir(parents=True, exist_ok=True)
        state_path, tfvars_path, inventory_path = _terraform_state_paths(config.release_id, state_path_root)
        lifecycle_path = _lifecycle_state_path(config.release_id, state_path_root)
        local_sidecars = (tfvars_path, inventory_path, lifecycle_path)
        if remote_backend:
            try:
                remote_state = _terraform_state_pull(
                    module_dir=module_path,
                    terraform_bin=terraform_bin,
                    allow_missing=True,
                )
            except RuntimeError as exc:
                raise ReleaseStateUnverifiable(
                    f"Existing release state for {config.release_id!r} is unavailable: "
                    f"{UNVERIFIABLE_STATE_PREFIX}: durable Terraform state could not be read "
                    f"({exc}). Restore backend access before retrying."
                ) from exc
            if (
                remote_state is not None and admitted_snapshot is not None
                and not any(path.exists() for path in local_sidecars)
            ):
                _recover_snapshot_import_checkpoint(
                    config, snapshot=admitted_snapshot, sidecars=local_sidecars,
                    bundle_uri=recovery_bundle_uri, run_attempt=run_attempt, gcloud_bin=gcloud_bin,
                )
            if remote_state is not None and not all(path.is_file() for path in local_sidecars):
                raise ReleaseStateUnverifiable(
                    f"Existing release state conflict for {config.release_id!r}: "
                    f"{UNVERIFIABLE_STATE_PREFIX}: durable Terraform state exists but the "
                    "tfvars, inventory, and lifecycle recovery sidecars are incomplete. "
                    "Restore the protected recovery bundle before retrying."
                )
            if remote_state is not None:
                lifecycle_state = _read_json_object(lifecycle_path)
                if (
                    lifecycle_state is None
                    or lifecycle_state.get("release_id") != config.release_id
                    or not isinstance(lifecycle_state.get("outputs"), Mapping)
                ):
                    raise ReleaseStateUnverifiable(
                        f"Existing release state conflict for {config.release_id!r}: "
                        f"{UNVERIFIABLE_STATE_PREFIX}: lifecycle recovery marker is malformed "
                        "or has no immutable Terraform output handoff. Restore the protected "
                        "recovery bundle before retrying."
                    )
            if remote_state is None and any(path.is_file() for path in (state_path, *local_sidecars)):
                raise ReleaseStateUnverifiable(
                    f"Existing release state conflict for {config.release_id!r}: "
                    f"{UNVERIFIABLE_STATE_PREFIX}: local recovery evidence exists but the "
                    "release-scoped durable Terraform state is absent. The evidence is preserved "
                    "and must be inspected before a new apply."
                )
        lifecycle_state = _read_json_object(lifecycle_path) if lifecycle_path.is_file() else None
        if lifecycle_path.is_file() and (
            lifecycle_state is None or lifecycle_state.get("release_id") != config.release_id
        ):
            raise ReleaseStateUnverifiable("Existing lifecycle checkpoint is invalid for this release")
        prior_import = (lifecycle_state or {}).get("snapshot_import")
        if prior_import is not None and (admitted_snapshot is None or not isinstance(prior_import, Mapping)):
            raise ReleaseStateUnverifiable("Existing snapshot import checkpoint requires the same admitted snapshot")

        # Validate immutable release identity against existing state BEFORE any write or apply
        identity_errors = validate_immutable_release_identity(config, state_path_root)
        if identity_errors:
            message = f"Existing release state conflict for {config.release_id!r}: {'; '.join(identity_errors)}"
            # Both branches refuse before touching anything, so the caller must not
            # run failure-path cleanup. Unverifiable state is reported separately
            # because it needs a human to inspect the state files.
            if any(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in identity_errors):
                raise ReleaseStateUnverifiable(message)
            raise ReleaseIdentityConflict(message)
        if prior_import is not None and prior_import.get("status") not in ("submitting", "submitted", "imported"):
            raise ReleaseStateUnverifiable("Staging snapshot copy or submit outcome is unknown. Inspect the existing operation before retry")
        if admitted_snapshot is not None and prior_import is None and (remote_state is not None or state_path.is_file()):
            raise ReleaseStateUnverifiable("Existing release has no verified snapshot import checkpoint")

        # Preserve existing authoritative created_at if already provisioned
        created_at = config.created_at or resources[0].created_at
        if tfvars_path.is_file():
            try:
                prev_vars = json.loads(tfvars_path.read_text(encoding="utf-8"))
                previous_created_at = str(prev_vars.get("created_at", "")).strip()
            except Exception as exc:
                # Unreachable while the identity guard above holds, but a raw
                # RuntimeError here would be classified as a live apply failure and
                # trigger a destroy of the existing release.
                raise ReleaseStateUnverifiable(
                    f"Existing release state conflict for {config.release_id!r}: "
                    f"{UNVERIFIABLE_STATE_PREFIX}: tfvars file {tfvars_path.name} could not be read "
                    f"({type(exc).__name__}: {exc})."
                ) from exc
            if previous_created_at:
                created_at = previous_created_at
        elif inventory_path.is_file():
            try:
                inv = json.loads(inventory_path.read_text(encoding="utf-8"))
                if isinstance(inv, list) and inv and isinstance(inv[0], dict):
                    previous_created_at = str(inv[0].get("created_at", "")).strip()
                    if previous_created_at:
                        created_at = previous_created_at
            except Exception:
                pass

        apply_config = dataclasses.replace(config, created_at=created_at)
        authoritative_created_dt = parse_timestamp(created_at)
        authoritative_labels = generate_staging_labels(
            release_id=apply_config.release_id,
            candidate_sha=apply_config.candidate_sha,
            manifest_digest=apply_config.manifest_digest,
            owner_task_id=apply_config.owner_task_id,
            tenant_id=apply_config.tenant_id,
            ttl_hours=apply_config.ttl_hours,
            created_at=authoritative_created_dt,
            additional_labels=apply_config.additional_labels,
        )
        tfvars_path.write_text(
            json.dumps(generate_tfvars(apply_config), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        inventory_path.write_text(
            json.dumps(
                [
                    {
                        "type": resource.resource_type,
                        "name": resource.resource_name,
                        "id": resource.resource_id,
                        "release_id": resource.release_id,
                        "raw_release_id": apply_config.release_id,
                        "labels": dict(authoritative_labels),
                        "created_at": created_at,
                        "expires_at": format_timestamp(
                            authoritative_created_dt + timedelta(hours=apply_config.ttl_hours)
                        ),
                    }
                    for resource in resources
                ],
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        _write_lifecycle_state(
            apply_config.release_id,
            state_path_root,
            status="creating",
            identity=generate_tfvars(apply_config),
            outputs=(lifecycle_state or {}).get("outputs") if prior_import is not None else None,
            snapshot_import=prior_import,
        )

        if initialize and not initialized:
            _run_terraform(
                module_dir=module_path,
                terraform_bin=terraform_bin,
                arguments=["init", "-input=false", "-upgrade=false", *backend_args],
            )
        apply_arguments = [
            "apply",
            "-input=false",
            "-auto-approve",
            f"-var-file={tfvars_path}",
        ]
        if not remote_backend:
            apply_arguments.insert(3, f"-state={state_path}")
        if prior_import is None:
            snapshot_targets = [f"-target={STAGING_SQL_BUCKET_ACCESS_ADDRESS}"] if admitted_snapshot is not None else []
            _run_terraform(
                module_dir=module_path,
                terraform_bin=terraform_bin,
                arguments=[*apply_arguments, f"-target={STAGING_MIGRATION_JOB_ADDRESS}", *snapshot_targets],
            )
        migration_job = get_ephemeral_resource_names(
            apply_config.release_id, apply_config.project_id, tenant_id=apply_config.tenant_id
        )["cloud_run_migration_job"]
        # The runtime SA's Cloud SQL and secret grants were created seconds
        # ago and take a minute or two to propagate; the migration is
        # idempotent (alembic upgrade head), so a refused connection is retried.
        migration_attempts = 0 if prior_import is not None else STAGING_MIGRATION_EXECUTE_ATTEMPTS
        for attempt in range(1, migration_attempts + 1):
            try:
                _live_gcloud(
                    [
                        "run",
                        "jobs",
                        "execute",
                        migration_job,
                        f"--region={apply_config.region}",
                        f"--project={apply_config.project_id}",
                        "--wait",
                        "--quiet",
                    ],
                    gcloud_bin=gcloud_bin,
                    timeout=1900.0,
                )
                break
            except RuntimeError:
                if attempt == STAGING_MIGRATION_EXECUTE_ATTEMPTS:
                    raise
                time.sleep(STAGING_MIGRATION_RETRY_SECONDS)
        snapshot_import = None
        if admitted_snapshot is not None:
            partial_outputs = _terraform_output_values(
                module_dir=module_path, terraform_bin=terraform_bin,
                state_path=None if remote_backend else state_path,
            )
            target = _staging_snapshot_target(apply_config, partial_outputs)

            def save_snapshot_import(checkpoint: Mapping[str, Any]) -> None:
                bound_checkpoint = dict(checkpoint)
                if recovery_bundle_uri:
                    bound_checkpoint["recovery"] = {
                        "run_attempt": run_attempt,
                        "tfvars_sha256": hashlib.sha256(tfvars_path.read_bytes()).hexdigest(),
                        "inventory_sha256": hashlib.sha256(inventory_path.read_bytes()).hexdigest(),
                    }
                _write_lifecycle_state(
                    apply_config.release_id, state_path_root, status="creating",
                    identity=generate_tfvars(apply_config), outputs=target, snapshot_import=bound_checkpoint,
                )
                if recovery_bundle_uri:
                    phase = _snapshot_import_phase(bound_checkpoint)
                    name = f"snapshot-import-{run_attempt}-{phase}-{lifecycle_path.name}"
                    try:
                        _persist_recovery_sidecars(
                            recovery_bundle_uri,
                            {tfvars_path.name: tfvars_path, inventory_path.name: inventory_path, name: lifecycle_path},
                            gcloud_bin=gcloud_bin,
                        )
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                        raise ReleaseStateUnverifiable("Snapshot import recovery checkpoint could not be persisted") from exc

            snapshot_import = _import_staging_snapshot(
                apply_config, snapshot=admitted_snapshot, target=target, prior=prior_import,
                save_checkpoint=save_snapshot_import, gcloud_bin=gcloud_bin,
            )
        _run_terraform(
            module_dir=module_path,
            terraform_bin=terraform_bin,
            arguments=apply_arguments,
        )
        outputs: dict[str, Any] = {}
        if outputs_path is not None:
            outputs = _terraform_output_values(
                module_dir=module_path,
                terraform_bin=terraform_bin,
                state_path=None if remote_backend else state_path,
            )
            output_errors = validate_staging_outputs(
                outputs,
                release_id=apply_config.release_id,
                candidate_sha=apply_config.candidate_sha,
                manifest_digest=apply_config.manifest_digest,
                project_id=apply_config.project_id,
                worker_image=apply_config.worker_image,
                scheduler_image=apply_config.scheduler_image,
            )
            if apply_config.audit_worm and not outputs.get("staging_audit_worm"):
                output_errors.append("Terraform did not return the admitted Full Staging audit binding.")
            if output_errors:
                raise RuntimeError("Invalid Terraform staging output handoff: " + "; ".join(output_errors))
            output_path = outputs_path.expanduser().resolve()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(outputs, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        _write_lifecycle_state(
            apply_config.release_id,
            state_path_root,
            status="created",
            identity=generate_tfvars(apply_config),
            outputs=outputs or None,
            snapshot_import=snapshot_import,
        )
        return {"success": True, "outputs": outputs}

    return execute


def make_terraform_deletion_executor(
    release_id: str,
    *,
    module_dir: Path = DEFAULT_EPHEMERAL_MODULE_DIR,
    state_dir: Path = DEFAULT_EPHEMERAL_STATE_DIR,
    terraform_bin: str = "terraform",
    initialize: bool = True,
    backend_bucket: str = "",
    backend_prefix: str = "",
    gcloud_bin: str = "gcloud",
) -> Callable[[Mapping[str, Any]], bool]:
    """Build a release-scoped live destroy executor.

    The first exact-label match performs one destroy against that release's
    state. Later matches are acknowledged because the same Terraform destroy
    removed the complete release graph. No project-wide destroy is possible.
    The release's Web NEG is first detached from the persistent staging load
    balancer (a NEG in use cannot be deleted); a newer release's stays.
    """
    module_path = module_dir.expanduser().resolve()
    state_path_root = state_dir.expanduser().resolve()
    state_path, tfvars_path, inventory_path = _terraform_state_paths(release_id, state_path_root)
    backend_args = _terraform_backend_arguments(
        backend_bucket=backend_bucket,
        backend_prefix=backend_prefix,
    ) if backend_bucket or backend_prefix else []
    remote_backend = bool(backend_args)
    attempted = False
    destroy_success = False

    def execute(_resource: Mapping[str, Any]) -> bool:
        nonlocal attempted, destroy_success
        if attempted:
            return destroy_success
        attempted = True

        if not module_path.is_dir():
            raise RuntimeError(f"Terraform module directory does not exist: {module_path}")
        marker_path = _lifecycle_state_path(release_id, state_path_root)
        marker = _read_json_object(marker_path) if marker_path.is_file() else None
        if marker_path.is_file() and (marker is None or marker.get("release_id") != release_id):
            raise ReleaseStateUnverifiable("Existing lifecycle checkpoint is invalid for release cleanup")
        snapshot_import = (marker or {}).get("snapshot_import")
        if snapshot_import is not None and (
            not isinstance(snapshot_import, Mapping) or snapshot_import.get("hold_released") is not True
        ):
            raise ReleaseStateUnverifiable("Snapshot import must be reconciled before destroying this release")
        if remote_backend:
            _validate_backend_prefix_for_release(backend_prefix, release_id)
        if not state_path.is_file() or not tfvars_path.is_file():
            if remote_backend and tfvars_path.is_file():
                pass
            else:
                raise RuntimeError(
                    f"No release-scoped Terraform state for cleanup of {release_id!r}: {state_path}"
                )
        if initialize:
            _run_terraform(
                module_dir=module_path,
                terraform_bin=terraform_bin,
                arguments=["init", "-input=false", "-upgrade=false", *backend_args],
            )
        if remote_backend:
            # Do not let `destroy` turn an unavailable/empty backend into a
            # successful no-op. The release state must already be present.
            _terraform_state_pull(module_dir=module_path, terraform_bin=terraform_bin)
        release_vars = _read_json_object(tfvars_path) or {}
        release_project = str(release_vars.get("project_id") or "").strip()
        release_region = str(release_vars.get("region") or "").strip()
        if not release_project or not release_region:
            raise RuntimeError(
                f"Release tfvars for {release_id!r} do not record project_id and region; the release "
                "Web NEG cannot be detached from the staging load balancer before destroy"
            )
        set_staging_web_load_balancer_backend(
            project_id=release_project,
            region=release_region,
            network_endpoint_group=get_ephemeral_resource_names(release_id, release_project)["web_neg"],
            attached=False,
            gcloud_bin=gcloud_bin,
        )
        destroy_arguments = [
            "destroy",
            "-input=false",
            "-auto-approve",
            f"-var-file={tfvars_path}",
        ]
        if not remote_backend:
            destroy_arguments.insert(3, f"-state={state_path}")
        _run_terraform(
            module_dir=module_path,
            terraform_bin=terraform_bin,
            arguments=destroy_arguments,
        )
        destroy_success = True
        # The live resources are gone; remove the local release receipt inputs
        # so a later cleanup cannot mistake stale inventory for live resources.
        for path in (
            state_path,
            tfvars_path,
            inventory_path,
            _lifecycle_state_path(release_id, state_path_root),
        ):
            path.unlink(missing_ok=True)
        return True

    return execute


def create_ephemeral_staging(
    config: StagingConfig,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    creation_executor: Callable[
        [StagingConfig, Sequence[StagingResource]],
        bool | Sequence[dict[str, Any]] | Mapping[str, Any],
    ] | None = None,
    cleanup_executor: Callable[[Mapping[str, Any]], bool] | None = None,
) -> StagingLifecycleReceipt:
    """Create or plan an ephemeral staging environment instance.

    If creation execution fails on a live deployment, failure-path cleanup is
    immediately triggered to avoid leaving partial dangling resources, per
    ODP-DEPLOY-EPHEMERAL-STAGING-PROD-ROLLOUT-PLAN §15.
    """
    now_dt = now or datetime.now(UTC)
    errors = validate_staging_config(config, now=now_dt)
    if errors:
        return StagingLifecycleReceipt(
            action="create",
            release_id=config.release_id,
            candidate_sha=config.candidate_sha,
            manifest_digest_prefix=config.manifest_digest.replace("sha256:", "")[:16],
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[],
            errors=errors,
            remediation_required=False,
            metadata={"dry_run": dry_run},
        )

    creation_dt = parse_timestamp(config.created_at) if config.created_at else now_dt
    planned = plan_staging_resources(config, created_at=creation_dt, now=now_dt)
    planned_dicts = [
        {
            "type": r.resource_type,
            "name": r.resource_name,
            "id": r.resource_id,
            "release_id": r.release_id,
            "raw_release_id": r.release_id,
            "created_at": r.created_at,
            "expires_at": r.expires_at,
            "labels": dict(r.labels),
        }
        for r in planned
    ]

    if dry_run:
        resource_dicts = [
            {
                "type": r.resource_type,
                "name": r.resource_name,
                "id": r.resource_id,
                "status": "planned",
                "created_at": r.created_at,
                "expires_at": r.expires_at,
                "labels": dict(r.labels),
            }
            for r in planned
        ]
        return StagingLifecycleReceipt(
            action="create",
            release_id=config.release_id,
            candidate_sha=config.candidate_sha,
            manifest_digest_prefix=config.manifest_digest.replace("sha256:", "")[:16],
            success=True,
            timestamp=format_timestamp(now_dt),
            resources=resource_dicts,
            errors=[],
            remediation_required=False,
            metadata={
                "dry_run": True,
                "ttl_hours": config.ttl_hours,
                "project_id": config.project_id,
                "region": config.region,
                "scheduler_paused": True,
            },
        )

    # Non-dry-run without an executor cannot claim live provisioning
    if creation_executor is None:
        return StagingLifecycleReceipt(
            action="create",
            release_id=config.release_id,
            candidate_sha=config.candidate_sha,
            manifest_digest_prefix=config.manifest_digest.replace("sha256:", "")[:16],
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[
                {
                    "type": r.resource_type,
                    "name": r.resource_name,
                    "id": r.resource_id,
                    "status": "not_provisioned",
                    "created_at": r.created_at,
                    "expires_at": r.expires_at,
                    "labels": dict(r.labels),
                }
                for r in planned
            ],
            errors=["Non-dry-run creation requires a creation_executor or live provisioning backend."],
            remediation_required=True,
            remediation_notes="No creation executor was supplied to perform live resource provisioning.",
            metadata={"dry_run": False},
        )

    exec_success = True
    execution_metadata: dict[str, Any] = {}
    is_conflict = False
    state_unverifiable = False
    try:
        exec_res = creation_executor(config, planned)
        if isinstance(exec_res, Mapping):
            exec_success = bool(exec_res.get("success", True))
            if isinstance(exec_res.get("outputs"), Mapping):
                execution_metadata["lifecycle_outputs"] = dict(exec_res["outputs"])
        elif isinstance(exec_res, Sequence) and not isinstance(exec_res, (str, bytes, bytearray)):
            exec_success = bool(exec_res)
        else:
            exec_success = bool(exec_res)
    except Exception as exc:
        exec_success = False
        err_msg = str(exc)
        errors.append(f"Creation executor failed: {err_msg}")
        # A conflict means the executor refused before mutating anything, so the
        # resources named in the plan may still be a live release. Cleaning them
        # up would destroy exactly what the guard protected.
        if isinstance(exc, ReleaseIdentityConflict):
            is_conflict = True
            state_unverifiable = isinstance(exc, ReleaseStateUnverifiable)
        elif "Existing release state conflict" in err_msg or "Immutable release identity" in err_msg:
            is_conflict = True
            state_unverifiable = UNVERIFIABLE_STATE_PREFIX in err_msg

    cleanup_receipt: dict[str, Any] | None = None
    if not exec_success and not is_conflict:
        # Failure path: trigger exact cleanup per rollout plan §15
        if cleanup_executor is not None:
            try:
                c_receipt = cleanup_ephemeral_staging(
                    release_id=config.release_id,
                    project_id=config.project_id,
                    resource_inventory=planned_dicts,
                    dry_run=False,
                    now=now_dt,
                    deletion_executor=cleanup_executor,
                    allow_empty=True,
                )
                cleanup_receipt = c_receipt.to_dict()
                if not c_receipt.success:
                    errors.extend([f"Failure-path cleanup error: {e}" for e in c_receipt.errors])
            except Exception as clean_exc:
                errors.append(f"Failure-path cleanup failed: {clean_exc}")
        else:
            errors.append("No cleanup executor available for failure-path cleanup.")

    resource_dicts = [
        {
            "type": r.resource_type,
            "name": r.resource_name,
            "id": r.resource_id,
            "status": "provisioned" if exec_success else "failed",
            "created_at": r.created_at,
            "expires_at": r.expires_at,
            "labels": dict(r.labels),
        }
        for r in planned
    ]

    # An identity conflict is a clean refusal and needs no remediation, but
    # unreadable state does: an operator has to inspect the preserved files.
    remediation_required = not exec_success and (not is_conflict or state_unverifiable)
    remediation_notes = ""
    if not exec_success:
        if state_unverifiable:
            remediation_notes = (
                "Creation rejected because existing release state could not be read or parsed; "
                "the existing release was preserved untouched and requires manual inspection "
                "before any rerun or cleanup."
            )
        elif is_conflict:
            remediation_notes = (
                "Creation rejected due to immutable release identity conflict; "
                "existing release state was preserved and not modified."
            )
        elif cleanup_receipt and cleanup_receipt.get("success"):
            remediation_notes = "Creation failed; failure-path cleanup succeeded in deleting partial staging resources."
        else:
            remediation_notes = "Creation failed and partial staging resources may require manual remediation."

    metadata = {
        "dry_run": False,
        "ttl_hours": config.ttl_hours,
        "project_id": config.project_id,
        "region": config.region,
        "scheduler_paused": True,
    }
    metadata.update(execution_metadata)
    if cleanup_receipt is not None:
        metadata["failure_cleanup_receipt"] = cleanup_receipt
    if is_conflict:
        metadata["existing_release_state_preserved"] = True
    if state_unverifiable:
        metadata["release_state_unverifiable"] = True

    return StagingLifecycleReceipt(
        action="create",
        release_id=config.release_id,
        candidate_sha=config.candidate_sha,
        manifest_digest_prefix=config.manifest_digest.replace("sha256:", "")[:16],
        success=exec_success,
        timestamp=format_timestamp(now_dt),
        resources=resource_dicts,
        errors=errors,
        remediation_required=remediation_required,
        remediation_notes=remediation_notes,
        metadata=metadata,
    )


def is_staging_ephemeral_resource(
    labels: Mapping[str, str],
    target_release_id: str,
    *,
    require_full_ownership: bool = True,
) -> bool:
    """Strictly verify if resource labels match the target ephemeral staging release.

    Requires full ownership labels (managed_by=terraform, app=oday-plus, environment=staging,
    ephemeral=true, release_id, candidate_sha, manifest_digest_prefix, owner_task).
    """
    target_clean = str(target_release_id).strip()
    if not target_clean or not RELEASE_ID_PATTERN.fullmatch(target_clean):
        return False

    actual_label = str(labels.get("release_id", "")).strip()
    if not actual_label:
        return False

    target_label = release_label_value(target_clean)
    # The label contains a hash of the raw id and is the only canonical
    # release identity accepted here.  Accepting the raw value as a label (or
    # treating a bounded label as a raw id) makes punctuation/case variants
    # indistinguishable and can delete the wrong release.
    if actual_label != target_label:
        return False

    if (
        labels.get("app") != "oday-plus"
        or labels.get("environment") != "staging"
        or labels.get("managed_by") != "terraform"
        or labels.get("ephemeral") != "true"
    ):
        return False

    if require_full_ownership:
        sha = str(labels.get("candidate_sha", "")).strip().lower()
        if not CANDIDATE_SHA_PATTERN.fullmatch(sha):
            return False
        digest_prefix = str(labels.get("manifest_digest_prefix", "")).strip().lower()
        if len(digest_prefix) != 16 or not re.fullmatch(r"^[0-9a-f]{16}$", digest_prefix):
            return False
        owner_task = str(labels.get("owner_task", "")).strip()
        if not owner_task:
            return False

        # A release without both immutable time labels is not safe to delete:
        # it cannot be proven to be within the staging TTL contract.
        created_str = str(labels.get("created_at", "")).strip()
        expires_str = str(labels.get("expires_at", "")).strip()
        if not created_str or not expires_str:
            return False
        try:
            created_at = parse_timestamp(created_str)
            expires_at = parse_timestamp(expires_str)
        except ValueError:
            return False
        if expires_at < created_at:
            return False

    return True


def cleanup_ephemeral_staging(
    release_id: str,
    *,
    project_id: str,
    resource_inventory: Sequence[Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    deletion_executor: Callable[[Mapping[str, Any]], bool] | None = None,
    allow_empty: bool = False,
) -> StagingLifecycleReceipt:
    """Destroy ephemeral staging resources strictly by exact label matching.

    Guarantees:
    - Never uses wildcards or project-wide deletions.
    - Explicitly verifies `ephemeral=true`, `managed_by=terraform`, `environment=staging`,
      `app=oday-plus`, and matching `release_id` and ownership labels.
    - Protected resources (prod/dev/shared infra) are never touched.
    - Empty inventory or zero matching resources is always rejected as non-success;
      ``allow_empty`` is retained only for compatibility and cannot bypass this gate.
    - Non-dry-run cleanup requires a deletion_executor.
    - If any deletion fails, a remediation task is marked.
    """
    now_dt = now or datetime.now(UTC)
    target_suffix = sanitize_release_suffix(release_id)

    # Reject empty, wildcard, or broad environment strings
    is_unsafe = (
        not target_suffix
        or target_suffix in ("all", "prod", "production", "dev", "staging")
        or any(char in release_id for char in ("*", "?", "[", "]", " ", "%", "/", "\\"))
        or not RELEASE_ID_PATTERN.fullmatch(release_id)
    )

    if is_unsafe:
        return StagingLifecycleReceipt(
            action="cleanup",
            release_id=release_id,
            candidate_sha="",
            manifest_digest_prefix="",
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[],
            errors=[f"Unsafe or invalid release_id for cleanup: {release_id!r}"],
            remediation_required=True,
            remediation_notes="Cleanup was aborted because release_id is unsafe or broad.",
        )

    inventory = resource_inventory if resource_inventory is not None else []
    matching_resources: list[Mapping[str, Any]] = []
    # Track all same-release inventory entries, including ones that fail
    # ownership validation. The CLI deletion executor is release-scoped: a
    # single terraform destroy removes the entire release graph. If any
    # same-release row has invalid or incomplete labels, the deletion is
    # refused because those rows cannot be proven to belong to the same
    # release and may be a different release's resources.
    same_release_all: list[Mapping[str, Any]] = []
    same_release_invalid: list[str] = []

    target_label = release_label_value(release_id)

    for res in inventory:
        labels = res.get("labels", {})
        if not isinstance(labels, Mapping):
            # A resource with non-mapping labels in the inventory is
            # unverifiable. If it carries no release signal at all, it is
            # irrelevant to this release's cleanup. But we cannot determine
            # that without readable labels, so conservatively flag it if it
            # shares the same inventory source.
            same_release_invalid.append(
                f"Resource {res.get('id', res.get('name', 'unknown'))!r} has non-mapping labels; "
                "its release identity cannot be verified"
            )
            continue

        # Check if this resource belongs to the same release (by label value)
        actual_label = str(labels.get("release_id", "")).strip()
        if actual_label == target_label:
            same_release_all.append(res)

        # Strictly check full label match for deletion eligibility
        if is_staging_ephemeral_resource(labels, release_id):
            matching_resources.append(res)

    # Fail closed: if the inventory contains same-release rows with invalid
    # or incomplete ownership labels, a release-scoped deletion would destroy
    # resources that could not be verified. This protects against the scenario
    # where the authoritative inventory is partial or has been corrupted.
    if same_release_invalid:
        return StagingLifecycleReceipt(
            action="cleanup",
            release_id=release_id,
            candidate_sha="",
            manifest_digest_prefix="",
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[],
            errors=[
                f"Inventory contains resources with unreadable labels; release-scoped cleanup "
                f"for {release_id!r} is refused to prevent destroying unverified siblings: "
                + "; ".join(same_release_invalid)
            ],
            remediation_required=True,
            remediation_notes=(
                "One or more inventory resources have non-mapping labels. The release-scoped "
                "deletion executor would destroy the entire release graph including unverifiable "
                "resources. Manual inspection of the inventory is required."
            ),
            metadata={
                "dry_run": dry_run,
                "matched_count": len(matching_resources),
                "invalid_count": len(same_release_invalid),
            },
        )

    # Fail closed: if the inventory has same-release rows that did NOT pass
    # full ownership validation (i.e. they share the release label but failed
    # is_staging_ephemeral_resource), the release-scoped destroy would take
    # them out alongside the verified ones.
    unverified_siblings = [
        r for r in same_release_all if r not in matching_resources
    ]
    if unverified_siblings:
        unverified_ids = [
            str(r.get("id") or r.get("name", "unknown")) for r in unverified_siblings
        ]
        return StagingLifecycleReceipt(
            action="cleanup",
            release_id=release_id,
            candidate_sha="",
            manifest_digest_prefix="",
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[],
            errors=[
                f"Release {release_id!r} has {len(unverified_siblings)} same-release resource(s) "
                f"with incomplete or invalid ownership labels: {', '.join(unverified_ids)}. "
                "Release-scoped cleanup is refused because the deletion executor would destroy "
                "the entire release graph including these unverified siblings."
            ],
            remediation_required=True,
            remediation_notes=(
                "Some resources share the release label but fail full ownership validation. "
                "The release-scoped deletion executor cannot safely target only verified resources. "
                "Repair the inventory labels or remove the unverified resources before retrying."
            ),
            metadata={
                "dry_run": dry_run,
                "matched_count": len(matching_resources),
                "unverified_sibling_count": len(unverified_siblings),
                "unverified_sibling_ids": unverified_ids,
            },
        )

    if not matching_resources:
        inventory_state = "empty inventory" if not inventory else "no exact ownership-label match"
        override_note = (
            " The allow_empty option cannot authorize a cleanup without verified resources."
            if allow_empty
            else ""
        )
        return StagingLifecycleReceipt(
            action="cleanup",
            release_id=release_id,
            candidate_sha="",
            manifest_digest_prefix="",
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[],
            errors=[
                f"No matching ephemeral staging resources found for release {release_id!r} in {inventory_state}."
                f"{override_note}"
            ],
            remediation_required=True,
            remediation_notes=(
                "Cleanup cannot report success without a verified inventory match; "
                "missing inventory requires an inventory/remediation check."
            ),
            metadata={
                "dry_run": dry_run,
                "matched_count": 0,
                "inventory_count": len(inventory),
                "allow_empty_requested": allow_empty,
            },
        )

    if not dry_run and deletion_executor is None and matching_resources:
        return StagingLifecycleReceipt(
            action="cleanup",
            release_id=release_id,
            candidate_sha="",
            manifest_digest_prefix="",
            success=False,
            timestamp=format_timestamp(now_dt),
            resources=[
                {
                    "id": str(res.get("id") or res.get("name", "unknown")),
                    "type": str(res.get("type", "unknown")),
                    "status": "not_deleted",
                    "labels": dict(res.get("labels", {})),
                }
                for res in matching_resources
            ],
            errors=["Non-dry-run cleanup requires a deletion_executor to perform real resource deletion."],
            remediation_required=True,
            remediation_notes="No deletion executor provided for live cleanup.",
            metadata={"dry_run": False, "matched_count": len(matching_resources)},
        )

    deleted: list[dict[str, Any]] = []
    errors: list[str] = []

    for res in matching_resources:
        res_id = str(res.get("id") or res.get("name", "unknown"))
        res_type = str(res.get("type", "unknown"))

        if dry_run:
            deleted.append({
                "id": res_id,
                "type": res_type,
                "status": "planned_deletion",
                "labels": dict(res.get("labels", {})),
            })
            continue

        success = True
        if deletion_executor is not None:
            try:
                success = deletion_executor(res)
            except Exception as exc:
                success = False
                errors.append(f"Failed to delete {res_type} {res_id}: {exc}")

        if success:
            deleted.append({
                "id": res_id,
                "type": res_type,
                "status": "deleted",
                "labels": dict(res.get("labels", {})),
            })
        else:
            if not any(res_id in err for err in errors):
                errors.append(f"Failed to delete {res_type} {res_id}")

    remediation_required = len(errors) > 0
    remediation_notes = (
        f"Remediation required for {len(errors)} resources that failed cleanup."
        if remediation_required
        else ""
    )

    return StagingLifecycleReceipt(
        action="cleanup",
        release_id=release_id,
        candidate_sha="",
        manifest_digest_prefix="",
        success=len(errors) == 0,
        timestamp=format_timestamp(now_dt),
        resources=deleted,
        errors=errors,
        remediation_required=remediation_required,
        remediation_notes=remediation_notes,
        metadata={"dry_run": dry_run, "matched_count": len(matching_resources)},
    )


REHEARSAL_STAGE_NAMES: tuple[str, ...] = (
    "db_expand_migration",
    "data_platform_snapshot",
    "api_web_authenticated_smoke",
    # The governed console origin: this release becomes the persistent load
    # balancer's backend, then DNS, the managed certificate and HTTPS on the
    # custom domain are read back. Fails closed until the registrar A record
    # points at the load balancer and the certificate is ACTIVE.
    "web_custom_domain",
    "worker_idempotency",
    "scheduler_oneshot",
    "backup_restore_drill",
    "rollback_rehearsal",
    "public_egress_denied_probe",
    "external_providers_disabled_readback",
    # ODP-CORE-OPS-STAGING-LIVE-GATE-001: the complete canonical live E2E
    # gate, last, against the restored release.
    "live_e2e_gate",
)


class GcloudExitError(RuntimeError):
    """A live gcloud command exited non-zero; ``returncode`` is its real exit status."""

    def __init__(self, message: str, *, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode


def _live_gcloud(
    args: Sequence[str],
    *,
    gcloud_bin: str = "gcloud",
    timeout: float = 900.0,
    capture_output: bool = False,
    raw_output: bool = False,
) -> str:
    """Run one live gcloud operation without putting its output in receipts.

    ``capture_output`` returns stdout stripped. ``raw_output`` returns the
    exact stdout bytes as UTF-8 text (no newline translation, no strip), so a
    hash of ``output.encode()`` is the hash of the object that was read.
    """

    process = subprocess.run(
        [gcloud_bin, *args],
        check=False,
        capture_output=True,
        text=not raw_output,
        timeout=timeout,
        env=os.environ.copy(),
    )
    if process.returncode != 0:
        raise GcloudExitError(
            f"gcloud {' '.join(str(arg) for arg in args[:4])} failed "
            f"with exit status {process.returncode}",
            returncode=process.returncode,
        )
    if raw_output:
        return process.stdout.decode("utf-8")
    return process.stdout.strip() if capture_output else ""


def _validate_recovery_bundle_location(release_id: str, bundle_uri: str, run_attempt: str) -> None:
    if not RELEASE_ID_PATTERN.fullmatch(release_id) or not re.fullmatch(
        rf"gs://[a-z0-9._-]+/oday-plus/ephemeral-staging/{re.escape(release_id)}/bundle", bundle_uri
    ):
        raise ValueError("Recovery bundle location is not bound to the release.")
    if not re.fullmatch(r"[1-9][0-9]*-[1-9][0-9]*", run_attempt):
        raise ValueError("Invalid recovery run attempt.")


def _read_recovery_sidecar(uri: str, *, gcloud_bin: str = "gcloud") -> tuple[bytes, str]:
    generation = _live_gcloud(
        ["storage", "objects", "describe", uri, "--format=value(generation)"],
        gcloud_bin=gcloud_bin, timeout=60, capture_output=True,
    )
    if not re.fullmatch(r"[1-9][0-9]*", generation):
        raise RuntimeError("Recovery sidecar has no valid object generation.")
    readback = subprocess.run(
        [gcloud_bin, "storage", "cat", f"{uri}#{generation}"],
        check=False, capture_output=True, timeout=120,
    )
    if readback.returncode != 0:
        raise RuntimeError("Recovery sidecar could not be read by generation.")
    return readback.stdout, generation


def _persist_recovery_sidecars(
    bundle_uri: str, sidecars: Mapping[str, Path], *, gcloud_bin: str = "gcloud",
) -> list[dict[str, Any]]:
    objects = []
    for name, file in sidecars.items():
        uri = f"{bundle_uri}/{name}"
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        _live_gcloud(["storage", "cp", "--no-clobber", str(file), uri], gcloud_bin=gcloud_bin, timeout=120)
        stored, generation = _read_recovery_sidecar(uri, gcloud_bin=gcloud_bin)
        if hashlib.sha256(stored).hexdigest() != digest:
            raise RuntimeError(f"Recovery sidecar {name} failed SHA-256 readback.")
        objects.append({
            "object_uri": uri,
            "generation": generation,
            "content_sha256": digest,
            "size_bytes": len(stored),
            "verified_at": format_timestamp(datetime.now(UTC)),
        })
    return objects


_SNAPSHOT_IMPORT_PHASES = ("copying", "submitting", "submitted", "imported", "released")


def _snapshot_import_phase(checkpoint: Mapping[str, Any]) -> str:
    return "released" if checkpoint.get("hold_released") is True else str(checkpoint.get("status") or "")


def _recover_snapshot_import_checkpoint(
    config: StagingConfig,
    *,
    snapshot: Mapping[str, Any],
    sidecars: tuple[Path, Path, Path],
    bundle_uri: str,
    run_attempt: str,
    gcloud_bin: str,
) -> None:
    """Rehydrate the existing lifecycle sidecars for a same-run hosted retry."""
    tfvars_path, inventory_path, lifecycle_path = sidecars
    run_id, attempt = run_attempt.split("-")
    prefix = f"{bundle_uri}/snapshot-import-{run_id}-"
    pattern = re.compile(rf"{re.escape(prefix)}([1-9][0-9]*)-({'|'.join(_SNAPSHOT_IMPORT_PHASES)})-{re.escape(lifecycle_path.name)}")
    try:
        listing = _live_gcloud(
            ["storage", "ls", f"{bundle_uri}/*"], gcloud_bin=gcloud_bin, timeout=60, capture_output=True,
        )
        uris = listing.splitlines()
        if any(f"{bundle_uri}/{name}" in uris for name in (lifecycle_path.name, "staging-terraform-outputs.json")):
            raise ValueError("The original staging create bundle already exists")
        candidates = []
        for uri in uris:
            if not uri.startswith(prefix):
                continue
            match = pattern.fullmatch(uri)
            if match is None or int(match[1]) >= int(attempt):
                raise ValueError("Recovery checkpoint listing does not prove an earlier attempt of this run")
            candidates.append((int(match[1]), _SNAPSHOT_IMPORT_PHASES.index(match[2]), uri))
        if not candidates:
            raise ValueError("There is no same-run snapshot import recovery checkpoint")
        prior_attempt, phase_index, uri = max(candidates)
        phase = _SNAPSHOT_IMPORT_PHASES[phase_index]
        if phase == "copying":
            raise ValueError("The preceding snapshot copy outcome must be reconciled")
        marker_bytes, _ = _read_recovery_sidecar(uri, gcloud_bin=gcloud_bin)
        marker = json.loads(marker_bytes)
        if not isinstance(marker, Mapping) or not isinstance(marker.get("outputs"), Mapping):
            raise ValueError("Recovery lifecycle sidecar is not readable")
        checkpoint = marker.get("snapshot_import")
        if not isinstance(checkpoint, Mapping) or not isinstance(checkpoint.get("recovery"), Mapping):
            raise ValueError("Recovery lifecycle sidecar has no bound snapshot checkpoint")
        recovery = checkpoint["recovery"]
        target = _staging_snapshot_target(config, marker["outputs"])
        binding = _staging_snapshot_import_binding(config, snapshot, target)
        if (
            marker["release_id"] != config.release_id or marker["status"] != "creating"
            or any(checkpoint.get(key) != value for key, value in binding.items())
            or not valid_staging_snapshot_counts(
                checkpoint.get("copy_counts"), require_forecast=config.release_profile == "full",
            )
            or _snapshot_import_phase(checkpoint) != phase
            or recovery["run_attempt"] != f"{run_id}-{prior_attempt}"
            or (phase == "submitting" and checkpoint.get("operation") is not None)
            or (phase != "submitting" and not _SQL_OPERATION_NAME_PATTERN.fullmatch(str(checkpoint.get("operation") or "")))
        ):
            raise ValueError("Recovery checkpoint does not match the admitted snapshot, target, and operation")
        tfvars_bytes, _ = _read_recovery_sidecar(f"{bundle_uri}/{tfvars_path.name}", gcloud_bin=gcloud_bin)
        inventory_bytes, _ = _read_recovery_sidecar(f"{bundle_uri}/{inventory_path.name}", gcloud_bin=gcloud_bin)
        if (
            hashlib.sha256(tfvars_bytes).hexdigest() != recovery["tfvars_sha256"]
            or hashlib.sha256(inventory_bytes).hexdigest() != recovery["inventory_sha256"]
        ):
            raise ValueError("Recovery sidecar bytes changed after the snapshot checkpoint")
        tfvars = json.loads(tfvars_bytes)
        if not isinstance(tfvars, Mapping) or not isinstance(tfvars.get("created_at"), str):
            raise ValueError("Recovery Terraform inputs have no immutable creation time")
        created_at = tfvars["created_at"]
        if tfvars != generate_tfvars(dataclasses.replace(config, created_at=created_at)):
            raise ValueError("Recovery sidecars do not prove this release's original Terraform inputs")
        if datetime.now(UTC) >= parse_timestamp(created_at) + timedelta(hours=config.ttl_hours):
            raise ValueError("The original staging release has expired")
        for path, data in zip(sidecars, (tfvars_bytes, inventory_bytes, marker_bytes), strict=True):
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(data)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise ReleaseStateUnverifiable(f"Prior staging snapshot checkpoint could not be safely recovered: {exc}") from exc


def persist_staging_recovery(
    *,
    release_id: str,
    state_dir: Path,
    bundle_uri: str,
    receipt_path: Path,
    candidate_sha: str,
    manifest_digest: str,
    run_attempt: str,
    outputs_path: Path | None = None,
    create_receipt_path: Path | None = None,
) -> None:
    """Persist this release's sidecars and prove their exact stored bytes."""
    _validate_recovery_bundle_location(release_id, bundle_uri, run_attempt)
    if not CANDIDATE_SHA_PATTERN.fullmatch(candidate_sha) or not SHA256_DIGEST_PATTERN.fullmatch(manifest_digest):
        raise ValueError("Recovery requires the exact candidate SHA and manifest digest.")
    if (outputs_path is None) == (create_receipt_path is None):
        raise ValueError("Supply Terraform outputs for create or the create receipt path for final persistence.")
    receipt_path.unlink(missing_ok=True)
    marker_path = _lifecycle_state_path(release_id, state_dir)
    _, tfvars, inventory = _terraform_state_paths(release_id, state_dir)
    identity = {"release_id": release_id, "candidate_sha": candidate_sha, "manifest_digest": manifest_digest}
    initial_lifecycle = None
    if outputs_path is None:
        if not marker_path.is_file():
            return  # create did not get far enough to leave state
        # Keep the object naming used by the existing closeout reader.
        sidecars = {f"hold-{run_attempt}-{marker_path.name}": marker_path}
    else:
        sidecars = {
            tfvars.name: tfvars,
            inventory.name: inventory,
            marker_path.name: marker_path,
            "staging-terraform-outputs.json": outputs_path,
        }
    if any(not file.is_file() for file in sidecars.values()):
        raise ValueError("One or more required recovery sidecars are missing.")
    bound_tfvars = _read_json_object(tfvars)
    if bound_tfvars is None or any(bound_tfvars.get(key) != value for key, value in identity.items()):
        raise ValueError("Recovery sidecars do not match the admitted release identity.")
    marker = _read_json_object(marker_path)
    status = marker.get("status") if marker and marker.get("release_id") == release_id else None
    permitted_statuses = ("created",) if outputs_path is not None else ("verified", "held")
    if status not in permitted_statuses:
        raise ValueError("Lifecycle checkpoint does not match this recovery phase and release.")

    if create_receipt_path is not None:
        if create_receipt_path.is_file():
            create = _read_json_object(create_receipt_path)
            if (
                create is None
                or any(create.get(key) != value for key, value in identity.items())
                or create.get("phase") != "create"
                or create.get("run_attempt") != run_attempt
                or create.get("status") != "created"
                or not isinstance(create.get("objects"), list)
            ):
                raise ValueError("Create receipt is invalid or belongs to a different release or attempt.")
            created_uri = f"{bundle_uri}/{marker_path.name}"
            rows = [row for row in create["objects"] if isinstance(row, dict) and row.get("object_uri") == created_uri]
            if len(rows) != 1:
                raise ValueError("Create receipt must contain this release's initial lifecycle object.")
            initial = rows[0]
            generation = initial.get("generation")
            digest = initial.get("content_sha256")
            if (
                not isinstance(generation, str)
                or not re.fullmatch(r"[1-9][0-9]*", generation)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                raise ValueError("Create receipt lacks a valid lifecycle generation and content SHA-256.")
            initial_lifecycle = {"object_uri": created_uri, "generation": generation, "content_sha256": digest}
        elif status == "verified":
            raise ValueError("Verified staging recovery requires its create receipt.")

    objects = _persist_recovery_sidecars(bundle_uri, sidecars)

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        **identity,
        "phase": "final" if create_receipt_path is not None else "create",
        "status": status,
        "run_attempt": run_attempt,
        "secret_values_redacted": True,
        "objects": objects,
    }
    if create_receipt_path is not None:
        receipt["initial_lifecycle"] = initial_lifecycle
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def _live_cloud_run_field(
    payload: Mapping[str, Any],
    paths: Sequence[Sequence[str | int]],
    *,
    field_name: str,
    value_type: type = str,
) -> Any:
    """Read one Cloud Run field across the supported gcloud JSON dialects."""

    for path in paths:
        value: Any = payload
        for component in path:
            if isinstance(component, int):
                if not isinstance(value, list) or component >= len(value):
                    value = None
                    break
                value = value[component]
            else:
                if not isinstance(value, Mapping) or component not in value:
                    value = None
                    break
                value = value[component]
        if isinstance(value, value_type) and value:
            if not isinstance(value, str):
                return value
            if value.strip():
                return value.strip()
    raise RuntimeError(f"Cloud Run {field_name} readback is missing from the live resource")


_CLOUD_RUN_EGRESS_ANNOTATION = "run.googleapis.com/vpc-access-egress"
_CLOUD_RUN_EGRESS_CANONICAL = {
    "all": "ALL_TRAFFIC",
    "all-traffic": "ALL_TRAFFIC",
    "ALL_TRAFFIC": "ALL_TRAFFIC",
    "private-ranges-only": "PRIVATE_RANGES_ONLY",
    "PRIVATE_RANGES_ONLY": "PRIVATE_RANGES_ONLY",
}
_CLOUD_RUN_EGRESS_PATHS: tuple[tuple[str, ...], ...] = (
    ("spec", "template", "metadata", "annotations", _CLOUD_RUN_EGRESS_ANNOTATION),
    ("metadata", "annotations", _CLOUD_RUN_EGRESS_ANNOTATION),
    ("template", "template", "vpcAccess", "egress"),
    ("template", "vpcAccess", "egress"),
    ("spec", "template", "spec", "template", "spec", "vpcAccess", "egress"),
    ("spec", "template", "spec", "vpcAccess", "egress"),
    ("spec", "template", "vpcAccess", "egress"),
    ("vpcAccess", "egress"),
)


def _live_cloud_run_egress(payload: Mapping[str, Any], *, field_name: str) -> str:
    """Read Cloud Run VPC egress the way the dev release path does.

    Same rule as ``cloud_run_job_vpc_egress`` in cloud_run_release_traffic.sh:
    ``gcloud ... describe`` returns the v1 shape, whose egress is the
    ``run.googleapis.com/vpc-access-egress`` annotation (``all-traffic``); the
    v2 shape carries ``vpcAccess.egress`` (``ALL_TRAFFIC``). Every location is
    read and the readback fails closed when none carries a value, a value is
    not a recognised setting, or two locations disagree.
    """

    observed: dict[str, str] = {}
    for path in _CLOUD_RUN_EGRESS_PATHS:
        value: Any = payload
        for key in path:
            if not isinstance(value, Mapping) or key not in value:
                break
            value = value[key]
        else:
            location = ".".join(path)
            if not isinstance(value, str) or value not in _CLOUD_RUN_EGRESS_CANONICAL:
                raise RuntimeError(
                    f"Cloud Run {field_name} at {location} is not a recognised setting: {value!r}"
                )
            observed[location] = _CLOUD_RUN_EGRESS_CANONICAL[value]
    if not observed:
        raise RuntimeError(f"Cloud Run {field_name} readback is missing from the live resource")
    if len(set(observed.values())) != 1:
        raise RuntimeError(f"Cloud Run {field_name} readback is contradictory: {observed}")
    return next(iter(observed.values()))


_CLOUD_RUN_JOB_ENV_PATHS: tuple[tuple[str | int, ...], ...] = (
    ("template", "template", "containers", 0, "env"),
    ("spec", "template", "spec", "template", "spec", "containers", 0, "env"),
)


def _live_cloud_run_job_env(
    payload: Mapping[str, Any],
    env_name: str,
    *,
    field_name: str,
) -> str:
    """Read one non-secret literal env value from a Cloud Run job description.

    Checks both the v2 (``template.template.containers[0].env``) and gcloud v1
    (``spec.template.spec.template.spec.containers[0].env``) describe shapes and
    fails closed if the entry is missing, secret-backed, empty, or contradictory.
    """

    observed: dict[str, str] = {}
    for path in _CLOUD_RUN_JOB_ENV_PATHS:
        value: Any = payload
        for component in path:
            if isinstance(component, int):
                if not isinstance(value, list) or component >= len(value):
                    value = None
                    break
                value = value[component]
            else:
                if not isinstance(value, Mapping) or component not in value:
                    value = None
                    break
                value = value[component]
        if not isinstance(value, list):
            continue
        location = ".".join(str(part) for part in path)
        for index, entry in enumerate(value):
            if not isinstance(entry, Mapping) or entry.get("name") != env_name:
                continue
            if entry.get("valueSource") is not None or entry.get("valueFrom") is not None:
                raise RuntimeError(
                    f"Cloud Run {field_name} ({env_name}) at {location}[{index}] "
                    "must be a non-secret literal env value"
                )
            raw = entry.get("value")
            if not isinstance(raw, str) or not raw.strip():
                raise RuntimeError(
                    f"Cloud Run {field_name} ({env_name}) at {location}[{index}] is empty or invalid"
                )
            observed[f"{location}[{index}]"] = raw.strip()
    if not observed:
        raise RuntimeError(
            f"Cloud Run {field_name} ({env_name}) readback is missing from the live resource"
        )
    if len(set(observed.values())) != 1:
        raise RuntimeError(f"Cloud Run {field_name} ({env_name}) readback is contradictory")
    return next(iter(observed.values()))


def _parse_live_bootstrap_expiry(raw: str) -> datetime:
    """Parse ``ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT`` strictly as a UTC timestamp."""

    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError(
            "Cloud Run identity bootstrap expiry (ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT) "
            "is not a valid ISO-8601 timestamp"
        ) from exc
    if parsed.tzinfo is None:
        raise RuntimeError(
            "Cloud Run identity bootstrap expiry (ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT) "
            "must carry a UTC offset"
        )
    return parsed.astimezone(UTC)


def _live_cloud_run_description(
    resource_kind: str,
    resource_name: str,
    *,
    project_id: str,
    region: str,
    gcloud_bin: str,
) -> Mapping[str, Any]:
    """Fetch a Cloud Run service/job description without exposing its env block."""

    collection = "services" if resource_kind == "service" else "jobs"
    return _live_gcloud_json(
        [
            "run",
            collection,
            "describe",
            resource_name,
            f"--region={region}",
            f"--project={project_id}",
        ],
        what=f"Cloud Run {resource_kind} description",
        gcloud_bin=gcloud_bin,
    )


def _live_gcloud_json(
    args: Sequence[str],
    *,
    what: str,
    gcloud_bin: str = "gcloud",
    expect: type = Mapping,
) -> Any:
    """Run one read-only gcloud command and return its JSON object (or list)."""

    raw = _live_gcloud([*args, "--format=json"], gcloud_bin=gcloud_bin, capture_output=True)
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{what} is not valid JSON") from exc
    if not isinstance(payload, expect):
        raise RuntimeError(f"{what} is not a JSON {'object' if expect is Mapping else 'array'}")
    return payload


def _submit_cloud_sql_operation(argv: Sequence[str], *, project_id: str, gcloud_bin: str) -> str:
    operation = _live_gcloud(
        [*argv, f"--project={project_id}", "--async", "--quiet", "--format=value(name)"],
        gcloud_bin=gcloud_bin, timeout=300, capture_output=True,
    )
    if not _SQL_OPERATION_NAME_PATTERN.fullmatch(operation):
        raise RuntimeError("Cloud SQL returned no operation id")
    return operation


def _await_cloud_sql_operation(
    operation: str,
    *,
    project_id: str,
    gcloud_bin: str,
    timeout: int,
) -> Mapping[str, Any]:
    if not _SQL_OPERATION_NAME_PATTERN.fullmatch(operation):
        raise RuntimeError("Invalid Cloud SQL operation id")
    _live_gcloud(
        ["sql", "operations", "wait", operation, f"--project={project_id}", f"--timeout={timeout}"],
        gcloud_bin=gcloud_bin, timeout=timeout + 120,
    )
    return _live_gcloud_json(
        ["sql", "operations", "describe", operation, f"--project={project_id}"],
        what="Cloud SQL operation description", gcloud_bin=gcloud_bin,
    )


def _cloud_sql_operation_matches(
    operation: Mapping[str, Any], *, operation_type: str, instance: str, project_id: str,
) -> bool:
    return (
        operation.get("status") == "DONE"
        and not operation.get("error")
        and operation.get("operationType") == operation_type
        and operation.get("targetId") == instance
        and operation.get("targetProject") == project_id
    )


_COMPUTE_REGION_NEG = re.compile(r"(?:^|/)projects/([^/]+)/regions/([^/]+)/networkEndpointGroups/([^/]+)$")


def set_staging_web_load_balancer_backend(
    *,
    project_id: str,
    region: str,
    network_endpoint_group: str,
    attached: bool,
    gcloud_bin: str = "gcloud",
) -> list[str]:
    """Move console-staging.oday-plus.com.tw onto (or off) one release's Web.

    This is the only step that changes which release the persistent staging
    load balancer serves. ``attached=True`` (the web_custom_domain verify
    stage) leaves exactly this release's serverless NEG on the backend
    service, replacing a previous release's -- a backend service holds one
    serverless NEG per region. ``attached=False`` (before a release's
    ``terraform destroy``) removes this release's NEG only, so cleaning up an
    older release never takes the domain from a newer one; with no load
    balancer applied there is nothing to detach. Any backend that is not a
    serverless NEG in this project is refused rather than changed. Returns the
    read-back backend groups.
    """

    own = f"projects/{project_id}/regions/{region}/networkEndpointGroups/{network_endpoint_group}"
    name = STAGING_WEB_LOAD_BALANCER_NAME

    def read_groups() -> list[str] | None:
        listed = _live_gcloud_json(
            ["compute", "backend-services", "list", f"--project={project_id}", f"--filter=name={name}"],
            what=f"staging Web load balancer backend service {name} listing",
            gcloud_bin=gcloud_bin,
            expect=list,
        )
        services = [entry for entry in listed if isinstance(entry, Mapping) and entry.get("name") == name]
        if not services:
            return None
        if len(services) != 1:
            raise RuntimeError(f"staging Web load balancer backend service {name} is not unique in {project_id}")
        backends = services[0].get("backends") or []
        if not isinstance(backends, list):
            raise RuntimeError(f"staging Web load balancer backend service {name} backends are unreadable")
        return [str(backend.get("group") or "") for backend in backends if isinstance(backend, Mapping)]

    def is_own(group: str) -> bool:
        return group == own or group.endswith(f"/{own}")

    def change(action: str, neg_name: str, neg_region: str) -> None:
        _live_gcloud(
            [
                "compute",
                "backend-services",
                action,
                name,
                "--global",
                f"--network-endpoint-group={neg_name}",
                f"--network-endpoint-group-region={neg_region}",
                f"--project={project_id}",
                "--quiet",
            ],
            gcloud_bin=gcloud_bin,
        )

    groups = read_groups()
    if groups is None:
        if attached:
            raise RuntimeError(
                f"persistent staging Web load balancer backend service {name} does not exist in "
                f"{project_id}: apply infra/terraform/load_balancer.tf in the staging foundation "
                "(web_load_balancer_enabled = true) before verifying a release"
            )
        return []
    for group in groups:
        if is_own(group) == attached:
            continue
        match = _COMPUTE_REGION_NEG.search(group)
        if match is None or match.group(1) != project_id:
            raise RuntimeError(
                f"staging Web load balancer backend {group!r} is not a serverless NEG in {project_id}; "
                "refusing to change it"
            )
        change("remove-backend", match.group(3), match.group(2))
    if attached and not any(is_own(group) for group in groups):
        change("add-backend", network_endpoint_group, region)

    final = read_groups() or []
    if attached and not (len(final) == 1 and is_own(final[0])):
        raise RuntimeError(
            f"staging Web load balancer backend readback is {final!r}; expected only this release's NEG {own}"
        )
    if not attached and any(is_own(group) for group in final):
        raise RuntimeError(f"staging Web load balancer still serves this release's NEG {own} after detaching it")
    return final


def _live_resolved_addresses(host: str) -> list[str]:
    """Every address public DNS returns for ``host`` (A and AAAA); empty if none."""

    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        return []
    return sorted({str(info[4][0]) for info in infos})


_IAM_CREDENTIALS_ENDPOINT = "https://iamcredentials.googleapis.com/v1"

# Container args for one-off release worker job executions. The job's own
# Terraform args stay the idempotency probe's (--max-jobs 1 --require-job).
STAGING_PUBLIC_EGRESS_PROBE_ARGS: tuple[str, ...] = (
    "product_ops/deployment/cloud_run_job_entrypoint.py",
    "public-egress-probe",
)
STAGING_SCHEDULER_DRAIN_WORKER_ARGS: tuple[str, ...] = (
    "product_ops/deployment/cloud_run_job_entrypoint.py",
    "worker",
    "--max-jobs",
    "4",
)

# Cloud Run rejects a traffic tag whose length plus the service name exceeds
# 46 characters (ReplaceService INVALID_ARGUMENT, staging deploy 43699516874:
# "rollback-probe" + "stg-odp-<12>-<8>-api" is 47). Release service names are
# at most 41 characters (24-character slug). Cloud Run also refuses a tag
# shorter than 3 characters (staging deploy 43742101252: "rb" was rejected with
# "must be at least 3 characters long"), so the tag is exactly 3.
_ROLLBACK_PROBE_TAG = "rbp"
_CLOUD_RUN_TAG_AND_SERVICE_MAX = 46
# A revision is named "<service>-<suffix>" and is capped at 63 characters, so
# the probe suffix is "rb-<release hash 8>-<candidate sha 8>" (20 characters):
# 41 + 1 + 20 = 62 for the longest release service name.
_CLOUD_RUN_REVISION_NAME_MAX = 63


def _live_deployer_access_token(*, gcloud_bin: str = "gcloud", purpose: str) -> str:
    """Return the deployer's own OAuth access token; it never enters a message."""

    access_token = _live_gcloud(
        ["auth", "print-access-token"],
        gcloud_bin=gcloud_bin,
        timeout=60,
        capture_output=True,
    )
    if not access_token:
        raise RuntimeError(f"deployer access token for {purpose} is empty")
    return access_token


def _live_identity_token(
    *,
    audience: str,
    operator_identity: str,
    gcloud_bin: str = "gcloud",
) -> str:
    """Mint a short-lived token only for the verified release-scoped identity.

    The deployer calls IAM Credentials ``generateIdToken`` on the release
    service account with its own access token, which needs only
    ``roles/iam.serviceAccountOpenIdTokenCreator`` (granted per release by the
    ephemeral staging module). ``gcloud auth print-identity-token
    --impersonate-service-account`` first mints an access token *as* that
    account (``generateAccessToken``), which needs the broader
    ``serviceAccountTokenCreator``; staging deploy 43699516874 failed every
    token-bearing verify stage on that.
    """

    access_token = _live_deployer_access_token(
        gcloud_bin=gcloud_bin, purpose="identity token minting"
    )
    url = (
        f"{_IAM_CREDENTIALS_ENDPOINT}/projects/-/serviceAccounts/"
        f"{urllib.parse.quote(operator_identity, safe='@.')}:generateIdToken"
    )
    request = urllib.request.Request(
        url,
        data=json.dumps({"audience": audience, "includeEmail": True}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - fixed IAM endpoint
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"generateIdToken for {operator_identity} failed with HTTP {exc.code}"
        ) from None
    except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(
            f"generateIdToken for {operator_identity} failed: {type(exc).__name__}"
        ) from None
    token = payload.get("token") if isinstance(payload, Mapping) else None
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("release-scoped identity token minting returned empty output")
    return token.strip()


_CLOUD_RUN_V2_ENDPOINT = "https://run.googleapis.com/v2"
_CLOUD_RUN_V2_REVISION_TARGET = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
_CLOUD_RUN_V2_OPERATION_NAME = re.compile(r"^projects/[^/?#]+/locations/[^/?#]+/operations/[^/?#]+$")
_CLOUD_RUN_V2_OPERATION_TIMEOUT_SECONDS = 900.0
_CLOUD_RUN_V2_OPERATION_POLL_SECONDS = 5.0


def _live_cloud_run_v2_request(
    method: str,
    url: str,
    access_token: str,
    *,
    body: Mapping[str, Any] | None = None,
    timeout: float = 60.0,
) -> Mapping[str, Any]:
    """Call the Cloud Run Admin API v2 with the deployer token.

    Failures name only the method, the resource path and the HTTP status or
    exception type: neither the token nor a response body ever reaches a
    message or an exception chain.
    """

    path = urllib.parse.urlsplit(url).path
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed Cloud Run endpoint
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Cloud Run Admin API v2 {method} {path} failed with HTTP {exc.code}"
        ) from None
    except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(
            f"Cloud Run Admin API v2 {method} {path} failed: {type(exc).__name__}"
        ) from None
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"Cloud Run Admin API v2 {method} {path} returned a non-object payload")
    return payload


class _LiveCloudRunV2Services:
    """Native Cloud Run Admin API v2 access to the release's services.

    The services are ``google_cloud_run_v2_service`` resources. Their
    ``volumes.cloud_sql_instance`` mount is an ALPHA CSI volume to the Knative
    v1 surface, so ``gcloud run services update`` / ``update-traffic``
    (ReplaceService) is refused outright; every mutation goes through v2
    PATCH and waits for its long-running operation.
    """

    def __init__(self, *, project_id: str, region: str, gcloud_bin: str) -> None:
        self._base = f"{_CLOUD_RUN_V2_ENDPOINT}/projects/{project_id}/locations/{region}/services"
        self._gcloud_bin = gcloud_bin

    def _token(self) -> str:
        # Minted per request: an operation can be polled for many minutes.
        return _live_deployer_access_token(gcloud_bin=self._gcloud_bin, purpose="Cloud Run Admin API v2")

    def _service_url(self, service_name: str) -> str:
        return f"{self._base}/{urllib.parse.quote(service_name, safe='')}"

    def get(self, service_name: str) -> Mapping[str, Any]:
        return _live_cloud_run_v2_request("GET", self._service_url(service_name), self._token())

    def patch(
        self,
        service_name: str,
        body: Mapping[str, Any],
        *,
        update_mask: str,
        force_new_revision: bool = False,
    ) -> Mapping[str, Any]:
        """PATCH the service and return its finished operation (fail closed)."""

        query = {"updateMask": update_mask}
        if force_new_revision:
            query = {"forceNewRevision": "true", **query}
        operation = _live_cloud_run_v2_request(
            "PATCH",
            f"{self._service_url(service_name)}?{urllib.parse.urlencode(query)}",
            self._token(),
            body=body,
        )
        return self._wait(service_name, operation)

    def _wait(self, service_name: str, operation: Mapping[str, Any]) -> Mapping[str, Any]:
        name = str(operation.get("name") or "").strip()
        if not _CLOUD_RUN_V2_OPERATION_NAME.fullmatch(name):
            raise RuntimeError(f"{service_name} Cloud Run v2 update did not return an operation")
        deadline = time.monotonic() + _CLOUD_RUN_V2_OPERATION_TIMEOUT_SECONDS
        while True:
            if operation.get("done") is True:
                error = operation.get("error")
                if error:
                    # google.rpc.Status from the service; it never carries the
                    # caller's bearer token.
                    code = error.get("code") if isinstance(error, Mapping) else None
                    message = str(error.get("message") or "")[:300] if isinstance(error, Mapping) else ""
                    raise RuntimeError(
                        f"{service_name} Cloud Run v2 operation failed with status code {code!r}: {message}"
                    )
                return operation
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"{service_name} Cloud Run v2 operation did not finish within "
                    f"{int(_CLOUD_RUN_V2_OPERATION_TIMEOUT_SECONDS)} seconds"
                )
            time.sleep(_CLOUD_RUN_V2_OPERATION_POLL_SECONDS)
            operation = _live_cloud_run_v2_request("GET", f"{_CLOUD_RUN_V2_ENDPOINT}/{name}", self._token())
            if str(operation.get("name") or "").strip() != name:
                raise RuntimeError(f"{service_name} Cloud Run v2 operation readback does not match")


def _live_json_get(url: str, token: str, *, timeout: float = 30.0) -> Mapping[str, Any]:
    """Read a release-scoped endpoint with a bearer token, without logging body data."""

    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - Terraform output URL
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"release-scoped endpoint readback failed for {url}: {type(exc).__name__}") from exc
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"release-scoped endpoint returned a non-object payload: {url}")
    return payload


def _live_http_get(
    url: str, token: str, *, transport_token: str = "", timeout: float = 30.0
) -> tuple[int, Mapping[str, Any], str]:
    """Read an endpoint whose refusal is itself evidence: ``(status, payload, error)``.

    Unlike :func:`_live_json_get`, an HTTP error status is returned rather than
    raised, so a 503 refusal can be asserted. A transport failure returns
    status 0 and a non-empty error, which no check accepts.

    With ``transport_token`` the Cloud Run invoker identity travels in
    ``X-Serverless-Authorization`` and ``token`` is the application bearer
    only, as the live E2E gate's API client sends them.
    """

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if transport_token:
        headers["X-Serverless-Authorization"] = f"Bearer {transport_token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - Terraform output URL
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return 0, {}, f"release-scoped endpoint readback failed for {url}: {type(exc).__name__}"
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except ValueError:
        payload = {}
    return status, payload if isinstance(payload, Mapping) else {}, ""


def _live_web_operator_requires_login(
    web_uri: str, *, transport_token: str, correlation_id: str
) -> tuple[bool, str]:
    """Web readback: the protected route sends an anonymous visitor to sign-in.

    The production Web runtime answers /operator with a redirect to /login,
    not JSON, so it is judged by the live gate's own rule: a same-origin
    /login redirect with returnTo=/operator whose landing page answers 200.
    """

    gate = _live_e2e_gate()
    origin = gate._normalize_origin(web_uri, allow_http=False)
    web = gate.UrllibHttpClient(
        origin,
        timeout=30,
        bearer_token="",
        operator_role="",
        operator_subject="",
        operator_tenant="",
        correlation_id=correlation_id,
        transport_token=transport_token,
    )
    checks: list[Any] = []
    gate._check_web_login(http=web, web_url=origin, checks=checks)
    failed = [check for check in checks if not check.ok]
    if failed or not checks:
        return False, failed[0].detail if failed else "no web login check ran"
    return True, ""


def _live_health_is_valid(payload: Mapping[str, Any]) -> bool:
    """Require explicit health/readback values instead of treating HTTP 200 as proof."""

    status = str(payload.get("status") or "").strip().lower()
    return status in {"ok", "healthy", "ready", "pass", "passed"}


def _load_live_state_for_release(
    release_id: str,
    state_dir: Path,
    *,
    require_statuses: frozenset[str] = frozenset({"created", "verification_failed", "held"}),
    remote_state_verified: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    """Load and prove the release state before verification or retention."""

    state_path, tfvars_path, inventory_path = _terraform_state_paths(release_id, state_dir)
    marker_path = _lifecycle_state_path(release_id, state_dir)
    errors: list[str] = []
    required_files = (
        ("Terraform state", state_path),
        ("Terraform tfvars", tfvars_path),
        ("release ownership inventory", inventory_path),
        ("lifecycle state", marker_path),
    )
    for label, path in required_files:
        if remote_state_verified and label == "Terraform state":
            continue
        if not path.is_file():
            errors.append(f"{label} for release {release_id!r} is missing: {path.name}")

    marker = _read_json_object(marker_path) if marker_path.is_file() else None
    if marker is None and marker_path.is_file():
        errors.append(f"lifecycle state for release {release_id!r} is unreadable")
    elif marker is not None and marker.get("status") not in require_statuses:
        errors.append(
            f"release {release_id!r} has lifecycle status {marker.get('status')!r}; "
            f"expected one of {sorted(require_statuses)}"
        )

    tfvars = _read_json_object(tfvars_path) if tfvars_path.is_file() else None
    if tfvars is None and tfvars_path.is_file():
        errors.append(f"Terraform tfvars for release {release_id!r} is unreadable")
    elif tfvars is not None:
        if str(tfvars.get("release_id", "")).strip() != release_id:
            errors.append("Terraform tfvars release_id does not match the requested release")

    inventory: list[dict[str, Any]] = []
    if inventory_path.is_file():
        try:
            raw_inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            raw_inventory = None
        if not isinstance(raw_inventory, list) or not raw_inventory:
            errors.append("release ownership inventory is not a non-empty JSON array")
        else:
            inventory = [row for row in raw_inventory if isinstance(row, dict)]
            if len(inventory) != len(raw_inventory):
                errors.append("release ownership inventory contains an unreadable resource row")
            for row in inventory:
                labels = row.get("labels")
                if (
                    row.get("raw_release_id") != release_id
                    or not isinstance(labels, Mapping)
                    or not is_staging_ephemeral_resource(labels, release_id)
                ):
                    errors.append(
                        "release ownership inventory contains a resource that cannot prove "
                        "full release-scoped staging ownership"
                    )
                    break
    return marker, inventory, errors


# --- Isolated A->B backup/restore rehearsal (#1783 W3) ---
#
# The staging drill restores the release database into itself, which is not
# an independent restore. The A/B mode of the same stage adds that proof: a
# synthetic fixture with a unique marker in a fresh source instance A, an
# on-demand backup of A, a restore of that backup into a different fresh
# instance B and real SQL on B compared with what was written to A. The two
# instances are created by the operator outside this module; their names are
# derived from the release id, so the stage and its cleanup accept exactly
# these two and nothing else -- no old database, other release or staging
# foundation instance can be restored over or deleted.

RESTORE_AB_SCHEMA = "odp.restore_rehearsal_ab.v1"
RESTORE_AB_INSTANCE_PREFIX = "oday-rst-"
RESTORE_AB_DATABASE = "odp_restore_ab"
RESTORE_AB_FIXTURE_TABLE = "odp_restore_fixture"
RESTORE_AB_FIXTURE_ROWS = 64
RESTORE_AB_MAX_VCPU = 4
RESTORE_AB_MAX_MEMORY_MIB = 15 * 1024
RESTORE_AB_MAX_DISK_GB = 100
RESTORE_AB_OPERATION_TIMEOUT_SECONDS = 1800
RESTORE_AB_SQL_TIMEOUT_SECONDS = 600
_RESTORE_AB_TIER_PATTERN = re.compile(r"^db-custom-(\d+)-(\d+)$")
_SQL_OPERATION_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_SQL_BACKUP_ID_PATTERN = re.compile(r"^[0-9]{1,20}$")
_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _staging_snapshot_target(config: StagingConfig, partial: Mapping[str, Any]) -> dict[str, str]:
    names = get_ephemeral_resource_names(config.release_id, config.project_id, tenant_id=config.tenant_id)
    expected = {
        "release_id": config.release_id,
        "staging_project_id": config.project_id,
        "staging_cloud_sql_instance": config.cloud_sql_instance_name,
        "staging_database_name": names["database_name"],
        "staging_database_user": names["database_user"],
        "staging_data_bucket": names["bucket_name"],
        "staging_tenant_id": names["tenant_id"],
    }
    if any(partial.get(key) != value for key, value in expected.items()):
        raise ReleaseStateUnverifiable("Staging snapshot target handoff is outside the isolated release scope")
    return expected


def _staging_snapshot_import_binding(
    config: StagingConfig, snapshot: Mapping[str, Any], target: Mapping[str, str],
) -> dict[str, Any]:
    digest = snapshot["content_sha256"]
    key = f"rehearsal/{config.release_id}/snapshot-{digest.removeprefix('sha256:')}.sql"
    return {
        "release_id": config.release_id, "candidate_sha": config.candidate_sha,
        "manifest_digest": config.manifest_digest, "target": dict(target),
        "snapshot_id": snapshot["id"], "source_uri": snapshot["uri"],
        "object_generation": int(snapshot["object_generation"]), "content_sha256": digest,
        "data_contract_digest": snapshot["data_contract_digest"],
        "destination_uri": f"gs://{target['staging_data_bucket']}/{key}",
    }


def _snapshot_import_context_matches(
    operation: Mapping[str, Any], target: Mapping[str, str], destination_uri: str,
) -> bool:
    context = operation.get("importContext")
    return (
        operation.get("operationType") == "IMPORT"
        and operation.get("targetId") == target["staging_cloud_sql_instance"]
        and operation.get("targetProject") == target["staging_project_id"]
        and isinstance(context, Mapping)
        and context.get("database") == target["staging_database_name"]
        and context.get("importUser") == target["staging_database_user"]
        and context.get("uri") == destination_uri
        and context.get("fileType") == "SQL"
    )


def _recover_submitted_snapshot_operation(
    target: Mapping[str, str], destination_uri: str, checkpoint: Mapping[str, Any], *, gcloud_bin: str,
) -> str:
    earliest = parse_timestamp(str(checkpoint.get("submit_requested_at") or ""))
    operations = _live_gcloud_json(
        ["sql", "operations", "list", f"--instance={target['staging_cloud_sql_instance']}",
         f"--project={target['staging_project_id']}", "--filter=operationType=IMPORT"],
        what="Cloud SQL snapshot operations", expect=list, gcloud_bin=gcloud_bin,
    )
    names = [
        str(operation.get("name") or "") for operation in operations
        if isinstance(operation, Mapping) and _snapshot_import_context_matches(operation, target, destination_uri)
        and parse_timestamp(str(operation.get("insertTime") or "")) >= earliest
    ]
    if len(names) != 1 or not _SQL_OPERATION_NAME_PATTERN.fullmatch(names[0]):
        raise ReleaseStateUnverifiable("Staging snapshot submit outcome is unknown without one exact Cloud SQL operation")
    return names[0]


def _import_staging_snapshot(
    config: StagingConfig,
    *,
    snapshot: Mapping[str, Any],
    target: Mapping[str, str],
    prior: Mapping[str, Any] | None,
    save_checkpoint: Callable[[Mapping[str, Any]], None],
    gcloud_bin: str,
) -> dict[str, Any]:
    """Import one immutable staged copy through the same Cloud SQL operation path as W3."""
    from google.cloud import storage

    from shared.infrastructure.object_store.client import check_bucket_residency, parse_gs_uri

    uri = snapshot["uri"]
    uri_error = staging_snapshot_uri_error(uri)
    if uri_error:
        raise RuntimeError(uri_error)
    source_bucket, source_key = parse_gs_uri(uri)
    check_bucket_residency("TW_ONLY", source_bucket)
    binding = _staging_snapshot_import_binding(config, snapshot, target)
    source_generation = binding["object_generation"]
    digest = binding["content_sha256"]
    destination_uri = binding["destination_uri"]
    _, destination_key = parse_gs_uri(destination_uri)
    if prior is not None and any(prior.get(key) != value for key, value in binding.items()):
        raise ReleaseStateUnverifiable("Existing staging snapshot checkpoint does not match the admitted target and source")
    require_forecast = config.release_profile == "full"
    if prior is not None and not valid_staging_snapshot_counts(prior.get("copy_counts"), require_forecast=require_forecast):
        raise ReleaseStateUnverifiable("Existing staging snapshot counts do not match the admitted release profile")
    checkpoint = dict(prior) if prior is not None else binding
    operation_name = checkpoint.get("operation")
    if prior is not None and prior.get("status") == "submitting" and operation_name is not None:
        raise ReleaseStateUnverifiable("Pending snapshot submit has an inconsistent operation checkpoint")
    if prior is not None and operation_name is None and prior.get("status") != "submitting":
        raise ReleaseStateUnverifiable("Staging snapshot submit outcome is unknown. Inspect the existing Cloud SQL operation before retry")

    client = storage.Client()
    destination = client.bucket(target["staging_data_bucket"]).blob(destination_key)
    if prior is None:
        if source_bucket == target["staging_data_bucket"]:
            raise RuntimeError("Staging snapshot source must be outside the writable rehearsal bucket")
        source = client.bucket(source_bucket).blob(source_key, generation=source_generation)
        with source.open("rb", raw_download=True, if_generation_match=source_generation) as stream:
            checkpoint["copy_counts"] = validate_staging_snapshot_sql(
                stream, tenant_id=target["staging_tenant_id"], content_sha256=digest,
                require_forecast=require_forecast,
            )
        checkpoint["status"] = "copying"
        save_checkpoint(checkpoint)
        destination.temporary_hold = True
        token = None
        try:
            while True:
                token, _, _ = destination.rewrite(
                    source, token=token, if_generation_match=0, if_source_generation_match=source_generation,
                )
                if token is None:
                    break
        except Exception as exc:
            raise ReleaseStateUnverifiable("Could not prove exclusive creation of the held Staging snapshot object") from exc
        checkpoint["destination_generation"] = destination.generation
        checkpoint["destination_metageneration"] = destination.metageneration
    try:
        held_generation = checkpoint["destination_generation"]
        held_metadata = checkpoint["destination_metageneration"]
        if type(held_generation) is not int or held_generation <= 0:
            raise RuntimeError("Held staging snapshot has no valid generation")
        if type(held_metadata) is not int or held_metadata <= 0:
            raise RuntimeError("Held staging snapshot has no valid metageneration")
        destination.reload(if_generation_match=held_generation)
        completed = checkpoint.get("status") == "imported"
        if not completed and (destination.temporary_hold is not True or destination.metageneration != held_metadata):
            raise RuntimeError("Staging snapshot object is not protected for the Cloud SQL import")
        if destination.content_encoding:
            raise RuntimeError("Staging snapshot object must be an uncompressed SQL file")
        with destination.open("rb", raw_download=True, if_generation_match=held_generation) as stream:
            if f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}" != digest:
                raise RuntimeError("Held staging snapshot SHA-256 does not match the admitted manifest")
        if operation_name is None:
            if prior is None:
                checkpoint.update(status="submitting", submit_requested_at=format_timestamp(datetime.now(UTC)))
                save_checkpoint(checkpoint)
                operation_name = _submit_cloud_sql_operation(
                    ["sql", "import", "sql", target["staging_cloud_sql_instance"], destination_uri,
                     f"--database={target['staging_database_name']}", f"--user={target['staging_database_user']}"],
                    project_id=config.project_id, gcloud_bin=gcloud_bin,
                )
            else:
                operation_name = _recover_submitted_snapshot_operation(target, destination_uri, checkpoint, gcloud_bin=gcloud_bin)
            checkpoint.update(status="submitted", operation=operation_name)
            save_checkpoint(checkpoint)
        operation = _await_cloud_sql_operation(
            operation_name, project_id=config.project_id, gcloud_bin=gcloud_bin,
            timeout=RESTORE_AB_OPERATION_TIMEOUT_SECONDS,
        )
        if (
            operation.get("name") != operation_name
            or not _cloud_sql_operation_matches(operation, operation_type="IMPORT", instance=config.cloud_sql_instance_name,
                                             project_id=config.project_id)
            or not _snapshot_import_context_matches(operation, target, destination_uri)
        ):
            raise RuntimeError("Cloud SQL did not prove the exact Staging snapshot import context")
        destination.reload(if_generation_match=held_generation)
        if not completed and (destination.temporary_hold is not True or destination.metageneration != held_metadata):
            raise RuntimeError("Staging snapshot hold changed during Cloud SQL import")
        checkpoint["status"] = "imported"
        if checkpoint.get("hold_released") is not True:
            save_checkpoint(checkpoint)
            if destination.temporary_hold is True:
                if destination.metageneration != held_metadata:
                    raise RuntimeError("Staging snapshot hold metadata changed before release")
                destination.temporary_hold = False
                destination.patch(if_generation_match=held_generation, if_metageneration_match=held_metadata)
            checkpoint["hold_released"] = True
        save_checkpoint(checkpoint)
    except ReleaseStateUnverifiable:
        raise
    except Exception as exc:
        # Never destroy or submit a second import when the first operation or
        # an interrupted provider response may already have written data.
        raise ReleaseStateUnverifiable(f"Staging snapshot import stopped with checkpoint preserved ({type(exc).__name__})") from exc
    return checkpoint


def _import_checkpoint_matches(
    checkpoint: object,
    *,
    snapshot: Mapping[str, Any],
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    outputs: Mapping[str, Any],
    require_forecast: bool,
) -> bool:
    if not isinstance(checkpoint, Mapping) or not isinstance(checkpoint.get("target"), Mapping):
        return False
    target = checkpoint["target"]
    target_keys = (
        "release_id", "staging_project_id", "staging_cloud_sql_instance", "staging_database_name",
        "staging_database_user", "staging_data_bucket", "staging_tenant_id",
    )
    return (
        all(isinstance(target.get(key), str) and target[key] == outputs.get(key) for key in target_keys)
        and checkpoint.get("release_id") == release_id
        and checkpoint.get("candidate_sha") == candidate_sha
        and checkpoint.get("manifest_digest") == manifest_digest
        and checkpoint.get("snapshot_id") == snapshot.get("id")
        and checkpoint.get("source_uri") == snapshot.get("uri")
        and str(checkpoint.get("object_generation")) == str(int(snapshot["object_generation"]))
        and checkpoint.get("content_sha256") == snapshot.get("content_sha256")
        and checkpoint.get("data_contract_digest") == snapshot.get("data_contract_digest")
        and checkpoint.get("status") == "imported"
        and checkpoint.get("hold_released") is True
        and _SQL_OPERATION_NAME_PATTERN.fullmatch(str(checkpoint.get("operation", ""))) is not None
        and type(checkpoint.get("destination_generation")) is int
        and checkpoint["destination_generation"] > 0
        and valid_staging_snapshot_counts(checkpoint.get("copy_counts"), require_forecast=require_forecast)
    )
# (step, Cloud SQL operationType, instance role) in execution order. Every
# step must read back DONE, without error, on exactly its own instance.
RESTORE_AB_STEPS: tuple[tuple[str, str, str], ...] = (
    ("create_database", "CREATE_DATABASE", "source"),
    ("seed_fixture", "IMPORT", "source"),
    ("source_readback", "EXPORT", "source"),
    ("backup", "BACKUP_VOLUME", "source"),
    # A row written to A after the backup: a readback that reached A instead
    # of the restored B counts one row too many.
    ("diverge_source", "IMPORT", "source"),
    ("restore", "RESTORE_VOLUME", "target"),
    ("target_readback", "EXPORT", "target"),
)


def restore_rehearsal_ab_instances(release_id: str) -> tuple[str, str]:
    """Return the only source (A) and target (B) instance names for a release."""

    rel_hash = compute_release_hash(release_id)
    return (
        f"{RESTORE_AB_INSTANCE_PREFIX}{rel_hash}-a",
        f"{RESTORE_AB_INSTANCE_PREFIX}{rel_hash}-b",
    )


def restore_ab_instance_errors(
    payload: Mapping[str, Any], *, name: str, project_id: str, region: str
) -> list[str]:
    """Judge one A/B instance readback against the approved cost envelope."""

    errors: list[str] = []
    settings = payload.get("settings") if isinstance(payload.get("settings"), Mapping) else {}
    if payload.get("name") != name:
        errors.append(f"{name}: readback names {payload.get('name')!r}")
    if payload.get("project") != project_id:
        errors.append(f"{name}: project is {payload.get('project')!r}, expected {project_id!r}")
    if payload.get("region") != region:
        errors.append(f"{name}: region is {payload.get('region')!r}, expected {region!r}")
    if payload.get("state") != "RUNNABLE":
        errors.append(f"{name}: state is {payload.get('state')!r}, expected 'RUNNABLE'")
    if str(payload.get("instanceType") or "") != "CLOUD_SQL_INSTANCE":
        errors.append(f"{name}: instance type is {payload.get('instanceType')!r}; replicas are not allowed")
    if not str(payload.get("databaseVersion") or "").startswith("POSTGRES_"):
        errors.append(f"{name}: database version is {payload.get('databaseVersion')!r}, expected PostgreSQL")
    failover = payload.get("failoverReplica")
    if (
        payload.get("masterInstanceName")
        or payload.get("replicaNames")
        or (isinstance(failover, Mapping) and failover.get("name"))
    ):
        errors.append(f"{name}: replicas are not allowed")
    if settings.get("availabilityType") != "ZONAL":
        errors.append(f"{name}: availability is {settings.get('availabilityType')!r}; only ZONAL (no HA) is allowed")
    if str(settings.get("edition") or "ENTERPRISE") != "ENTERPRISE":
        errors.append(f"{name}: edition is {settings.get('edition')!r}; only ENTERPRISE is priced")
    tier = _RESTORE_AB_TIER_PATTERN.fullmatch(str(settings.get("tier") or ""))
    if tier is None:
        errors.append(f"{name}: tier {settings.get('tier')!r} is not a db-custom machine type")
    elif int(tier.group(1)) > RESTORE_AB_MAX_VCPU or int(tier.group(2)) > RESTORE_AB_MAX_MEMORY_MIB:
        errors.append(
            f"{name}: tier {settings.get('tier')!r} exceeds {RESTORE_AB_MAX_VCPU} vCPU / "
            f"{RESTORE_AB_MAX_MEMORY_MIB} MiB"
        )
    try:
        disk_gb = int(str(settings.get("dataDiskSizeGb") or "0"))
    except ValueError:
        disk_gb = 0
    if not 0 < disk_gb <= RESTORE_AB_MAX_DISK_GB:
        errors.append(f"{name}: disk is {settings.get('dataDiskSizeGb')!r} GB; at most {RESTORE_AB_MAX_DISK_GB} GB")
    if settings.get("storageAutoResize"):
        try:
            limit = int(str(settings.get("storageAutoResizeLimit") or "0"))
        except ValueError:
            limit = 0
        if not 0 < limit <= RESTORE_AB_MAX_DISK_GB:
            errors.append(
                f"{name}: storage auto-resize must be off or limited to {RESTORE_AB_MAX_DISK_GB} GB "
                f"(limit {settings.get('storageAutoResizeLimit')!r})"
            )
    backup_config = settings.get("backupConfiguration")
    if isinstance(backup_config, Mapping) and (
        backup_config.get("enabled") or backup_config.get("pointInTimeRecoveryEnabled")
    ):
        errors.append(
            f"{name}: automated backups/PITR are on; only this run's on-demand backup of A is in the approved plan"
        )
    return [*errors, *restore_ab_retention_errors(settings, name=name)]


def restore_ab_retention_errors(settings: Mapping[str, Any], *, name: str) -> list[str]:
    """Anything that would outlive deleting an A/B instance outside the approved cleanup plan.

    The approved plan retires A's one on-demand backup and the two instances;
    a retained or final backup would stay billable after cleanup reports
    success. Shared by the verify envelope and the cleanup readback.
    """

    errors: list[str] = []
    if settings.get("deletionProtectionEnabled"):
        errors.append(f"{name}: deletion protection is on, so the approved cleanup could not retire it")
    final_backup = settings.get("finalBackupConfig")
    if isinstance(final_backup, Mapping) and final_backup.get("enabled"):
        errors.append(f"{name}: a final backup would outlive the approved cleanup")
    if settings.get("retainBackupsOnDelete"):
        errors.append(f"{name}: retainBackupsOnDelete would keep backups after the approved cleanup")
    return errors


def _restore_ab_fixture_payload(marker: str, row: int) -> str:
    return hashlib.sha256(f"{marker}:{row}".encode()).hexdigest()


def restore_ab_expected(marker: str, alembic_revision: str) -> dict[str, Any]:
    """What a faithful restore of the seeded fixture must read back, computed locally."""

    material = ",".join(
        f"{row}:{marker}:{_restore_ab_fixture_payload(marker, row)}"
        for row in range(1, RESTORE_AB_FIXTURE_ROWS + 1)
    )
    return {
        "database": RESTORE_AB_DATABASE,
        "alembic_revision": alembic_revision,
        "marker_rows": RESTORE_AB_FIXTURE_ROWS,
        "row_count": RESTORE_AB_FIXTURE_ROWS,
        "checksum": hashlib.sha256(material.encode()).hexdigest(),
    }


def restore_ab_fixture_sql(marker: str, alembic_revision: str) -> str:
    return (
        "CREATE TABLE alembic_version (version_num varchar(32) NOT NULL PRIMARY KEY);\n"
        f"INSERT INTO alembic_version (version_num) VALUES ('{alembic_revision}');\n"
        f"CREATE TABLE {RESTORE_AB_FIXTURE_TABLE} "
        "(id integer PRIMARY KEY, marker text NOT NULL, payload text NOT NULL);\n"
        f"INSERT INTO {RESTORE_AB_FIXTURE_TABLE} (id, marker, payload) "
        f"SELECT g, '{marker}', encode(sha256(convert_to('{marker}:' || g, 'UTF8')), 'hex') "
        f"FROM generate_series(1, {RESTORE_AB_FIXTURE_ROWS}) AS g;\n"
    )


def restore_ab_divergence_sql(marker: str) -> str:
    return (
        f"INSERT INTO {RESTORE_AB_FIXTURE_TABLE} (id, marker, payload) "
        f"VALUES ({RESTORE_AB_FIXTURE_ROWS + 1}, '{marker}', 'written-after-backup');\n"
    )


def restore_ab_readback_sql(marker: str) -> str:
    return (
        "SELECT current_database(), "
        "(SELECT string_agg(version_num, ';' ORDER BY version_num) FROM alembic_version), "
        f"(SELECT count(*) FROM {RESTORE_AB_FIXTURE_TABLE} WHERE marker = '{marker}'), "
        f"(SELECT count(*) FROM {RESTORE_AB_FIXTURE_TABLE}), "
        "(SELECT encode(sha256(convert_to(string_agg(id::text || ':' || marker || ':' || payload, ',' "
        f"ORDER BY id), 'UTF8')), 'hex') FROM {RESTORE_AB_FIXTURE_TABLE})"
    )


def _restore_ab_parse_readback(output: str) -> dict[str, Any]:
    rows = list(csv.reader(io.StringIO(output))) if output else []
    result: dict[str, Any] = {"rows_returned": len(rows)}
    if len(rows) == 1 and len(rows[0]) == 5:
        database, revision, marker_rows, row_count, checksum = rows[0]

        def count(value: str) -> int | None:
            return int(value) if value.strip().isdigit() else None

        result.update(
            database=database,
            alembic_revision=revision,
            marker_rows=count(marker_rows),
            row_count=count(row_count),
            checksum=checksum,
        )
    return result


def restore_ab_proof_errors(
    proof: Mapping[str, Any], *, release_id: str, project_id: str, alembic_revision: str
) -> list[str]:
    """The only pass rule for an A/B restore proof; any finding withholds the pass receipt."""

    errors: list[str] = []
    source, target = restore_rehearsal_ab_instances(release_id)
    if proof.get("schema") != RESTORE_AB_SCHEMA:
        errors.append("restore proof schema is not " + RESTORE_AB_SCHEMA)
    if proof.get("release_id") != release_id or proof.get("project_id") != project_id:
        errors.append("restore proof is not bound to this release and project")
    if not CANDIDATE_SHA_PATTERN.fullmatch(str(proof.get("candidate_sha") or "")):
        errors.append("restore proof is not bound to an exact candidate SHA")
    if not SHA256_DIGEST_PATTERN.fullmatch(str(proof.get("manifest_digest") or "")):
        errors.append("restore proof is not bound to the admitted manifest digest")
    if proof.get("source_instance") != source or proof.get("target_instance") != target or source == target:
        errors.append(f"restore proof instances are not the exact A/B allowlist {source}, {target}")
    if not ALEMBIC_REVISION_PATTERN.fullmatch(alembic_revision) or proof.get("alembic_revision") != alembic_revision:
        errors.append("restore proof does not carry the expected Alembic revision")
    marker = str(proof.get("marker") or "")
    if not re.fullmatch(rf"odp-rst-{compute_release_hash(release_id)}-[0-9a-f]{{16}}", marker):
        errors.append("restore proof has no unique release-bound fixture marker")
        return errors
    instances = {"source": source, "target": target}
    bound = proof.get("instances") if isinstance(proof.get("instances"), Mapping) else {}
    for role, name in instances.items():
        readback = bound.get(role) if isinstance(bound.get(role), Mapping) else {}
        create_time = str(readback.get("create_time") or "")
        if (
            readback.get("name") != name
            or not create_time
            or {"kind": "sql_instance", "name": name, "create_time": create_time} not in (proof.get("cleanup") or [])
        ):
            errors.append(f"{role} instance {name} is not bound to its creation identity in the cleanup plan")
    operations = [entry for entry in proof.get("operations") or [] if isinstance(entry, Mapping)]
    by_step: dict[str, Mapping[str, Any]] = {}
    for step, operation_type, role in RESTORE_AB_STEPS:
        entries = [entry for entry in operations if entry.get("step") == step]
        if len(entries) != 1:
            errors.append(f"{step}: expected exactly one operation readback, found {len(entries)}")
            continue
        entry = by_step[step] = entries[0]
        if not _SQL_OPERATION_NAME_PATTERN.fullmatch(str(entry.get("operation") or "")):
            errors.append(f"{step}: operation id is missing")
        if (
            entry.get("status") != "DONE"
            or entry.get("error")
            or entry.get("operation_type") != operation_type
            or entry.get("target_id") != instances[role]
            or entry.get("target_project") != project_id
        ):
            errors.append(
                f"{step}: operation readback is {entry.get('status')!r}/{entry.get('operation_type')!r} on "
                f"{entry.get('target_id')!r}; expected DONE/{operation_type} on {instances[role]}"
            )
    backup_id = str(proof.get("backup_id") or "")
    if not _SQL_BACKUP_ID_PATTERN.fullmatch(backup_id) or by_step.get("backup", {}).get("backup_id") != backup_id:
        errors.append("restore proof is not bound to the on-demand backup of A")
    expected = restore_ab_expected(marker, alembic_revision)
    expected_sql_sha256 = hashlib.sha256(restore_ab_readback_sql(marker).encode()).hexdigest()
    for role in ("source", "target"):
        step = f"{role}_readback"
        readback = proof.get(step)
        if not isinstance(readback, Mapping):
            errors.append(f"{step}: no SQL was executed")
            continue
        if readback.get("instance") != instances[role]:
            errors.append(f"{step}: SQL ran against {readback.get('instance')!r}, expected {instances[role]}")
        if readback.get("operation") != by_step.get(step, {}).get("operation"):
            errors.append(f"{step}: SQL output is not bound to its export operation")
        if readback.get("timed_out"):
            errors.append(f"{step}: SQL timed out after {readback.get('timeout_seconds')}s")
        exit_code = readback.get("exit_code")
        if type(exit_code) is not int or exit_code != 0:
            errors.append(f"{step}: SQL exit code is {exit_code!r}")
        if readback.get("sql_sha256") != expected_sql_sha256:
            errors.append(f"{step}: SQL hash is missing or is not the readback SQL")
        if not _SHA256_HEX_PATTERN.fullmatch(str(readback.get("output_sha256") or "")):
            errors.append(f"{step}: SQL output hash is missing")
        try:
            started = parse_timestamp(str(readback.get("started_at") or ""))
            ended = parse_timestamp(str(readback.get("ended_at") or ""))
            if ended < started:
                errors.append(f"{step}: SQL ended before it started")
        except ValueError:
            errors.append(f"{step}: SQL start/end UTC is missing")
        result = readback.get("result") if isinstance(readback.get("result"), Mapping) else {}
        if result.get("rows_returned") != 1:
            errors.append(f"{step}: SQL returned {result.get('rows_returned', 0)} rows, expected 1")
            continue
        for field in ("marker_rows", "row_count"):
            value = result.get(field)
            if type(value) is not int or value <= 0:
                errors.append(f"{step}: {field} is empty")
        for field, expected_value in expected.items():
            if result.get(field) != expected_value:
                errors.append(f"{step}: {field} is {result.get(field)!r}, expected {expected_value!r}")
    return errors


def cleanup_restore_rehearsal_ab(
    verify_receipt: Mapping[str, Any],
    *,
    release_id: str,
    project_id: str,
    dry_run: bool = True,
    gcloud_bin: str = "gcloud",
    now: datetime | None = None,
) -> StagingLifecycleReceipt:
    """Retire exactly the A/B instances and A's on-demand backup listed in the verify receipt.

    The plan comes only from the release's own backup_restore_drill proof and
    every entry must be one of the derived A/B names (or A's on-demand
    backup); a single entry outside that allowlist refuses the whole plan
    before any deletion. Names are reusable, so each instance entry carries
    the creation time it was verified with; a live run reads every planned
    instance back first and refuses the whole plan if one is missing, was
    recreated under the same name, or would retain backups past deletion.
    """

    errors: list[str] = []
    source, target = restore_rehearsal_ab_instances(release_id)
    proof: Any = None
    if verify_receipt.get("release_id") != release_id or verify_receipt.get("action") != "verify":
        errors.append("cleanup plan must come from this release's verify receipt")
    for stage in verify_receipt.get("resources") or []:
        if isinstance(stage, Mapping) and stage.get("stage") == "backup_restore_drill":
            stage_proof = stage.get("proof")
            proof = stage_proof.get("restore_ab") if isinstance(stage_proof, Mapping) else None
    if not isinstance(proof, Mapping):
        errors.append("verify receipt carries no A/B restore cleanup plan")
        proof = {}
    elif (
        proof.get("release_id") != release_id
        or proof.get("project_id") != project_id
        or proof.get("source_instance") != source
        or proof.get("target_instance") != target
    ):
        errors.append(f"restore proof is not bound to {project_id} and the exact A/B allowlist {source}, {target}")
    backups: list[dict[str, str]] = []
    instances: list[dict[str, str]] = []
    for entry in proof.get("cleanup") or []:
        if not isinstance(entry, Mapping):
            errors.append(f"cleanup entry outside the exact A/B allowlist refused: {entry!r}")
        elif (
            entry.get("kind") == "sql_instance"
            and set(entry) == {"kind", "name", "create_time"}
            and entry.get("name") in (source, target)
            and str(entry.get("create_time") or "")
        ):
            item = {"kind": "sql_instance", "name": str(entry["name"]), "create_time": str(entry["create_time"])}
            if any(known["name"] == item["name"] and known != item for known in instances):
                errors.append(f"cleanup plan binds {item['name']} to more than one creation identity")
            elif item not in instances:
                instances.append(item)
        elif (
            entry.get("kind") == "sql_backup"
            and set(entry) == {"kind", "instance", "backup_id"}
            and entry.get("instance") == source
            and _SQL_BACKUP_ID_PATTERN.fullmatch(str(entry.get("backup_id") or ""))
        ):
            item = {"kind": "sql_backup", "instance": source, "backup_id": str(entry["backup_id"])}
            if item not in backups:
                backups.append(item)
        else:
            errors.append(f"cleanup entry outside the exact A/B allowlist refused: {dict(entry)!r}")
    plan = [*backups, *instances]
    if not plan and not errors:
        errors.append("A/B restore cleanup plan is empty")
    if backups and {"kind": "sql_instance", "name": source} not in [
        {"kind": item["kind"], "name": item["name"]} for item in instances
    ]:
        errors.append(f"A's backup is planned without A's creation identity ({source})")
    if not errors and not dry_run:
        # Read every planned instance back before the first deletion.
        for item in instances:
            try:
                payload = _live_gcloud_json(
                    ["sql", "instances", "describe", item["name"], f"--project={project_id}"],
                    what=f"restore rehearsal instance {item['name']}",
                    gcloud_bin=gcloud_bin,
                )
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                errors.append(f"{item['name']}: creation identity could not be read back: {type(exc).__name__}: {exc}")
                continue
            if payload.get("name") != item["name"] or payload.get("project") != project_id:
                errors.append(f"{item['name']}: readback is not this instance in {project_id}")
            elif str(payload.get("createTime") or "") != item["create_time"]:
                errors.append(
                    f"{item['name']}: created {payload.get('createTime')!r}, not the verified "
                    f"{item['create_time']!r}; a same-name instance is not this run's"
                )
            settings = payload.get("settings") if isinstance(payload.get("settings"), Mapping) else {}
            errors.extend(restore_ab_retention_errors(settings, name=item["name"]))
    resources: list[dict[str, Any]] = []
    if not errors:
        for item in plan:
            if dry_run:
                resources.append({**item, "status": "planned"})
                continue
            if item["kind"] == "sql_backup":
                argv = ["sql", "backups", "delete", item["backup_id"], f"--instance={item['instance']}"]
            else:
                argv = ["sql", "instances", "delete", item["name"]]
            try:
                _live_gcloud(
                    [*argv, f"--project={project_id}", "--quiet"],
                    gcloud_bin=gcloud_bin,
                    timeout=RESTORE_AB_OPERATION_TIMEOUT_SECONDS,
                )
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                # Stop at the first failure: what is left stays for the owner.
                errors.append(f"{item['kind']} cleanup failed: {type(exc).__name__}: {exc}")
                break
            resources.append({**item, "status": "deleted"})
    return StagingLifecycleReceipt(
        action="cleanup-restore-ab",
        release_id=release_id,
        candidate_sha=str(verify_receipt.get("candidate_sha") or ""),
        manifest_digest_prefix=str(verify_receipt.get("manifest_digest_prefix") or ""),
        success=not errors,
        timestamp=format_timestamp(now or datetime.now(UTC)),
        resources=resources,
        errors=errors,
        remediation_required=bool(errors),
        remediation_notes=(
            "A/B restore rehearsal resources retired." if not errors and not dry_run
            else "A/B restore cleanup plan validated; nothing deleted." if not errors
            else "A/B restore cleanup refused or incomplete; remaining resources stay for the owner."
        ),
        metadata={
            "dry_run": dry_run,
            "allowlist": [source, target],
            "secret_values_redacted": True,
        },
    )


def resolve_restore_ab_service_accounts(
    release_id: str,
    *,
    project_id: str,
    region: str,
    gcloud_bin: str = "gcloud",
) -> tuple[str, ...]:
    """Read back the service accounts of exactly restore_rehearsal_ab_instances(release_id).

    Refuses if either derived A/B instance is missing, unreadable, fails
    ``restore_ab_instance_errors``, or lacks ``serviceAccountEmailAddress``.
    """

    source, target = restore_rehearsal_ab_instances(release_id)
    emails: list[str] = []
    for name in (source, target):
        try:
            payload = _live_gcloud_json(
                ["sql", "instances", "describe", name, f"--project={project_id}"],
                what=f"restore rehearsal instance {name}",
                gcloud_bin=gcloud_bin,
            )
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"restore rehearsal instance {name} could not be read back: {exc}") from None
        instance_errors = restore_ab_instance_errors(
            payload, name=name, project_id=project_id, region=region
        )
        if instance_errors:
            raise RuntimeError("; ".join(instance_errors))
        email = str(payload.get("serviceAccountEmailAddress") or "").strip()
        if not email or "@" not in email:
            raise RuntimeError(f"{name}: Cloud SQL serviceAccountEmailAddress readback is empty")
        if email not in emails:
            emails.append(email)
    return tuple(emails)


def make_live_rehearsal_executor(
    outputs: Mapping[str, Any],
    *,
    project_id: str,
    region: str,
    operator_identity: str,
    cloud_sql_instance: str = "",
    gcloud_bin: str = "gcloud",
    restore_ab_alembic_revision: str = "",
) -> Callable[[str, Mapping[str, Any]], Mapping[str, Any]]:
    """Build the only non-dry-run rehearsal executor.

    It consumes Terraform outputs exclusively. Job execution, endpoint
    readback, SQL export/import, and traffic rollback probes are all performed
    here so a verify receipt cannot be produced by the old no-op stage loop.

    With ``restore_ab_alembic_revision`` the backup_restore_drill stage, after
    the unchanged same-database drill, also proves an isolated A->B restore
    (see ``restore_rehearsal_ab_instances``); the revision is the one the
    synthetic fixture records and the restored B must read back.
    """

    if restore_ab_alembic_revision and not ALEMBIC_REVISION_PATTERN.fullmatch(restore_ab_alembic_revision):
        raise ValueError("Cannot create live rehearsal executor: the A/B restore Alembic revision is malformed")

    labels = outputs.get("resource_labels")
    if not isinstance(labels, Mapping):
        raise ValueError("Cannot create live rehearsal executor: Terraform resource_labels is unreadable")
    output_errors = validate_staging_outputs(
        outputs,
        release_id=str(outputs.get("release_id", "")),
        candidate_sha=str(labels.get("candidate_sha", "")),
        manifest_digest="sha256:" + str(labels.get("manifest_digest_prefix", "")) + "0" * 48,
        project_id=project_id,
        worker_image=str(outputs.get("staging_worker_image", "")),
        scheduler_image=str(outputs.get("staging_scheduler_image", "")),
    )
    if output_errors:
        raise ValueError("Cannot create live rehearsal executor: " + "; ".join(output_errors))

    if cloud_sql_instance:
        cloud_sql_instance, _ = resolve_cloud_sql_binding(
            cloud_sql_instance, project_id=project_id, region=region
        )
        if cloud_sql_instance != outputs["staging_cloud_sql_instance"]:
            raise ValueError("Cloud SQL binding does not match the Terraform output handoff")

    api_uri = str(outputs["staging_api_uri"]).rstrip("/")
    web_uri = str(outputs["staging_web_uri"]).rstrip("/")
    runtime_sa = str(outputs["staging_runtime_service_account"]).strip()
    if operator_identity.strip() != runtime_sa:
        raise ValueError(
            "staging rehearsal operator must exactly equal Terraform staging_runtime_service_account"
        )
    token_cache: dict[str, str] = {}
    identities_checked = False

    def ensure_release_identities_exist() -> None:
        nonlocal identities_checked
        if identities_checked:
            return
        for output_name in (
            "staging_runtime_service_account",
            "staging_web_service_account",
            "staging_worker_service_account",
        ):
            expected_identity = str(outputs[output_name]).strip()
            actual_identity = _live_gcloud(
                [
                    "iam",
                    "service-accounts",
                    "describe",
                    expected_identity,
                    f"--project={project_id}",
                    "--format=value(email)",
                ],
                gcloud_bin=gcloud_bin,
                capture_output=True,
            )
            if actual_identity != expected_identity:
                raise RuntimeError(
                    f"{output_name} existence readback does not match its immutable Terraform output"
                )
        identities_checked = True

    def token_for(audience: str) -> str:
        if audience not in token_cache:
            token_cache[audience] = _live_identity_token(
                audience=audience,
                operator_identity=operator_identity,
                gcloud_bin=gcloud_bin,
            )
        return token_cache[audience]

    def execute_service(output_name: str, image_output_name: str, kind: str) -> Mapping[str, Any]:
        service_name = str(outputs[output_name]).strip()
        expected_image = str(outputs[image_output_name]).strip()
        payload = _live_cloud_run_description(
            "service",
            service_name,
            project_id=project_id,
            region=region,
            gcloud_bin=gcloud_bin,
        )
        actual_image = _live_cloud_run_field(
            payload,
            (
                ("spec", "template", "containers", 0, "image"),
                ("spec", "template", "spec", "containers", 0, "image"),
                ("template", "containers", 0, "image"),
                ("template", "template", "containers", 0, "image"),
            ),
            field_name=f"{kind} service image",
        )
        if actual_image != expected_image:
            raise RuntimeError(
                f"{kind} service image readback does not match its immutable Terraform output"
            )
        if output_name == "staging_api_service_name" and outputs.get("staging_audit_worm"):
            _verify_live_staging_audit_env(payload, outputs["staging_audit_worm"])
        actual_egress = _live_cloud_run_egress(payload, field_name=f"{kind} service VPC egress")
        if actual_egress != "ALL_TRAFFIC":
            raise RuntimeError(
                f"{kind} service live VPC egress is {actual_egress!r}; expected ALL_TRAFFIC"
            )
        return {
            "success": True,
            "service": service_name,
            "image_digest": expected_image,
            "egress": actual_egress,
            "status": "verified",
        }

    def describe_verified_job(
        output_name: str,
        image_output_name: str,
        kind: str,
    ) -> tuple[str, str, str, Mapping[str, Any]]:
        job_name = str(outputs[output_name]).strip()
        expected_image = str(outputs[image_output_name]).strip()
        payload = _live_cloud_run_description(
            "job",
            job_name,
            project_id=project_id,
            region=region,
            gcloud_bin=gcloud_bin,
        )
        actual_image = _live_cloud_run_field(
            payload,
            (
                ("template", "template", "containers", 0, "image"),
                ("spec", "template", "spec", "template", "spec", "containers", 0, "image"),
            ),
            field_name=f"{kind} job image",
        )
        if actual_image != expected_image:
            raise RuntimeError(
                f"{kind} job image readback does not match its immutable Terraform output"
            )
        if outputs.get("staging_audit_worm"):
            actual_identity = _live_cloud_run_field(
                payload,
                (
                    ("template", "template", "serviceAccount"),
                    ("spec", "template", "spec", "template", "spec", "serviceAccountName"),
                ),
                field_name=f"{kind} job workload identity",
            )
            if actual_identity != outputs["staging_runtime_service_account"]:
                raise RuntimeError(f"{kind} job workload identity does not match the release-scoped runtime account")
            _verify_live_staging_audit_env(payload, outputs["staging_audit_worm"])
        actual_egress = _live_cloud_run_egress(payload, field_name=f"{kind} job VPC egress")
        if actual_egress != "ALL_TRAFFIC":
            raise RuntimeError(
                f"{kind} job live VPC egress is {actual_egress!r}; expected ALL_TRAFFIC"
            )
        return job_name, expected_image, actual_egress, payload

    def execute_job(
        output_name: str,
        image_output_name: str,
        kind: str,
        *,
        run: bool = True,
        args: Sequence[str] = (),
        verified_job: tuple[str, str, str] | None = None,
    ) -> Mapping[str, Any]:
        """Verify the live job's image and egress, then (with ``run``) execute it.

        ``args`` overrides the container args for this execution only; the
        image and ALL_TRAFFIC egress readback always precede the execution.
        """
        if verified_job is None:
            job_name, expected_image, actual_egress, _ = describe_verified_job(
                output_name, image_output_name, kind
            )
        else:
            job_name, expected_image, actual_egress = verified_job
        if not run:
            return {"success": True, "job": job_name, "image_digest": expected_image, "egress": actual_egress}
        _live_gcloud(
            [
                "run",
                "jobs",
                "execute",
                job_name,
                f"--region={region}",
                f"--project={project_id}",
                *([f"--args={','.join(args)}"] if args else []),
                "--wait",
                "--quiet",
            ],
            gcloud_bin=gcloud_bin,
        )
        return {
            "success": True,
            "job": job_name,
            "image_digest": expected_image,
            "egress": actual_egress,
            "execution": "succeeded",
        }

    def execute_public_egress_probe() -> Mapping[str, Any]:
        """Run the fixed public canary from the release-scoped worker job."""

        return {
            **execute_job(
                "staging_worker_job_name",
                "staging_worker_image",
                "public egress probe",
                args=STAGING_PUBLIC_EGRESS_PROBE_ARGS,
            ),
            "probe": "public_egress_denied",
            "status": "denied",
        }

    def endpoint(path: str) -> Mapping[str, Any]:
        audience = api_uri
        payload = _live_json_get(f"{audience}{path}", token_for(audience))
        if not _live_health_is_valid(payload):
            raise RuntimeError(f"release-scoped readback failed health contract for {path}")
        if (
            path == "/platform/version"
            and str(payload.get("release_sha") or "").strip()
            != str(outputs["resource_labels"]["candidate_sha"])
        ):
            raise RuntimeError("release-scoped version readback does not match candidate_sha")
        return {"success": True, "endpoint": f"{audience}{path}", "status": "verified"}

    def external_providers_disabled_readback(context: Mapping[str, Any]) -> Mapping[str, Any]:
        """Judge the served provider runtime by the live gate's consumer-only rule.

        Under ODP_REQUIRE_LIVE_DATA a healthy /platform/health always reports
        the live data mode, so provider state is read from its structured
        readiness fields rather than by scanning the payload text.
        """

        gate = _live_e2e_gate()
        config = staging_live_gate_config(
            outputs,
            release_profile=str(context.get("release_profile") or ""),
            manifest_digest=str(context.get("manifest_digest") or ""),
            bearer_token="",
            api_transport_token=token_for(api_uri),
        )
        payload = _live_json_get(f"{api_uri}/readiness", token_for(api_uri))
        provider = gate._as_dict(gate._as_dict(payload.get("details")).get("provider"))
        if not gate._disabled_provider_runtime_confirmed(config, provider):
            raise RuntimeError("release-scoped readiness does not prove external providers are disabled")
        return {"success": True, "endpoint": f"{api_uri}/readiness", "status": "verified"}

    def web_operator_requires_login() -> Mapping[str, Any]:
        ok, detail = _live_web_operator_requires_login(
            web_uri,
            transport_token=token_for(web_uri),
            correlation_id=f"staging-web-readback-{outputs['resource_labels']['candidate_sha'][:12]}",
        )
        if not ok:
            raise RuntimeError(f"release-scoped Web /operator readback failed: {detail}")
        return {"success": True, "endpoint": f"{web_uri}/operator", "status": "verified"}

    def web_custom_domain() -> Mapping[str, Any]:
        """Serve STAGING_WEB_PUBLIC_ORIGIN from this release and prove it.

        The release's NEG (Terraform output) must route to this release's Web
        service; it then becomes the persistent load balancer's only backend.
        The domain is accepted only when public DNS resolves it to exactly the
        load balancer's address, the HTTPS proxy carries the TLS 1.2 minimum
        SSL policy, the Google-managed certificate and its domain are ACTIVE,
        and an anonymous HTTPS request to /operator on the custom
        domain is redirected to sign-in -- through the load balancer, with the
        certificate validated and no Cloud Run token. Until the registrar A
        record points at the address, this stage fails naming the record.
        """

        neg_name = str(outputs["staging_web_network_endpoint_group"]).strip()
        web_service = str(outputs["staging_web_service_name"]).strip()
        neg = _live_gcloud_json(
            ["compute", "network-endpoint-groups", "describe", neg_name, f"--region={region}", f"--project={project_id}"],
            what=f"release Web NEG {neg_name} description",
            gcloud_bin=gcloud_bin,
        )
        cloud_run = neg.get("cloudRun")
        if not isinstance(cloud_run, Mapping) or str(cloud_run.get("service") or "") != web_service:
            raise RuntimeError(f"release Web NEG {neg_name} does not route to this release's Web service {web_service}")
        set_staging_web_load_balancer_backend(
            project_id=project_id,
            region=region,
            network_endpoint_group=neg_name,
            attached=True,
            gcloud_bin=gcloud_bin,
        )

        name = STAGING_WEB_LOAD_BALANCER_NAME
        host = str(urllib.parse.urlsplit(STAGING_WEB_PUBLIC_ORIGIN).hostname)
        rule = _live_gcloud_json(
            ["compute", "forwarding-rules", "describe", name, "--global", f"--project={project_id}"],
            what=f"staging Web load balancer forwarding rule {name} description",
            gcloud_bin=gcloud_bin,
        )
        address = str(rule.get("IPAddress") or "").strip()
        if not address or not str(rule.get("target") or "").endswith(f"/targetHttpsProxies/{name}"):
            raise RuntimeError(f"staging Web load balancer forwarding rule {name} does not front its HTTPS proxy")
        if str(rule.get("portRange") or "") not in {"443", "443-443"}:
            raise RuntimeError(f"staging Web load balancer forwarding rule {name} does not serve port 443")
        proxy = _live_gcloud_json(
            ["compute", "target-https-proxies", "describe", name, "--global", f"--project={project_id}"],
            what=f"staging Web load balancer HTTPS proxy {name} description",
            gcloud_bin=gcloud_bin,
        )
        # The foundation pins a minimum of TLS 1.2 on the HTTPS frontend.
        if not str(proxy.get("sslPolicy") or "").endswith(f"/sslPolicies/{name}"):
            raise RuntimeError(f"staging Web load balancer HTTPS proxy {name} does not carry the {name} SSL policy")
        ssl_policy = _live_gcloud_json(
            ["compute", "ssl-policies", "describe", name, "--global", f"--project={project_id}"],
            what=f"staging Web load balancer SSL policy {name} description",
            gcloud_bin=gcloud_bin,
        )
        min_tls_version = str(ssl_policy.get("minTlsVersion") or "")
        if min_tls_version != "TLS_1_2":
            raise RuntimeError(
                f"staging Web load balancer SSL policy {name} allows {min_tls_version or 'an unknown'} minimum TLS; expected TLS_1_2"
            )
        certificate: tuple[str, str, str] | None = None
        for certificate_url in proxy.get("sslCertificates") or []:
            certificate_name = str(certificate_url).rstrip("/").rsplit("/", 1)[-1]
            payload = _live_gcloud_json(
                ["compute", "ssl-certificates", "describe", certificate_name, "--global", f"--project={project_id}"],
                what=f"staging Web certificate {certificate_name} description",
                gcloud_bin=gcloud_bin,
            )
            managed = payload.get("managed")
            if payload.get("type") == "MANAGED" and isinstance(managed, Mapping) and host in (managed.get("domains") or []):
                domain_status = managed.get("domainStatus")
                certificate = (
                    certificate_name,
                    str(managed.get("status") or ""),
                    str(domain_status.get(host) or "") if isinstance(domain_status, Mapping) else "",
                )
                break
        if certificate is None:
            raise RuntimeError(f"staging Web load balancer {name} has no Google-managed certificate for {host}")
        resolved = _live_resolved_addresses(host)
        proof = {
            "host": host,
            "load_balancer": name,
            "address": address,
            "ssl_policy": name,
            "min_tls_version": min_tls_version,
            "dns": resolved,
            "certificate": certificate[0],
            "certificate_status": certificate[1],
            "domain_status": certificate[2],
            "network_endpoint_group": neg_name,
        }
        problems: list[str] = []
        if resolved != [address]:
            problems.append(
                f"DNS for {host} resolves to {resolved or 'nothing'}; the registrar must publish only "
                f"an A record {host} -> {address}"
            )
        if certificate[1:] != ("ACTIVE", "ACTIVE"):
            problems.append(
                f"managed certificate {certificate[0]} is {certificate[1] or 'unknown'} "
                f"({host}: {certificate[2] or 'unknown'}); Google provisions it only after {host} resolves to {address}"
            )
        if not problems:
            correlation_id = f"staging-web-domain-{outputs['resource_labels']['candidate_sha'][:12]}"
            deadline = time.monotonic() + STAGING_WEB_CUSTOM_DOMAIN_DEADLINE_SECONDS
            while True:
                ok, detail = _live_web_operator_requires_login(
                    STAGING_WEB_PUBLIC_ORIGIN, transport_token="", correlation_id=correlation_id
                )
                if ok:
                    break
                if time.monotonic() >= deadline:
                    problems.append(f"HTTPS readback of {STAGING_WEB_PUBLIC_ORIGIN}/operator failed: {detail}")
                    break
                time.sleep(STAGING_WEB_CUSTOM_DOMAIN_POLL_SECONDS)
        if problems:
            return {
                "success": False,
                "status": "failed",
                "detail": "staging Web custom domain is not serving this release: " + "; ".join(problems),
                "custom_domain": proof,
            }
        return {
            "success": True,
            "status": "verified",
            "endpoint": f"{STAGING_WEB_PUBLIC_ORIGIN}/operator",
            "custom_domain": proof,
        }

    def release_profile_readback(context: Mapping[str, Any]) -> dict[str, Any]:
        """Fail closed unless the runtime serves the admitted profile truthfully.

        A 503 readiness (for example an invalid profile) raises in the read.
        """

        expected = str(context.get("release_profile") or "")
        payload = _live_json_get(f"{api_uri}/readiness", token_for(api_uri))
        problems = staging_release_profile_errors(payload, expected_profile=expected)
        if problems:
            raise RuntimeError("staging release profile readback failed: " + "; ".join(problems))
        # A protected read: the API only trusts the release smoke principal
        # (its release-bound audience), so the bearer is that token and the
        # API-audience token is the Cloud Run transport credential alone.
        status, registry_payload, registry_error = _live_http_get(
            f"{api_uri}{LEARNINGHUB_MODELS_PATH}",
            token_for(staging_smoke_token_audience(str(outputs["release_id"]))),
            transport_token=token_for(api_uri),
        )
        checks = staging_model_gate_checks(
            payload,
            registry_status=status,
            registry_payload=registry_payload,
            registry_error=registry_error,
            expected_profile=expected,
        )
        failed = [f"{check.name}: {check.detail}" for check in checks if not check.ok]
        if failed:
            raise RuntimeError("staging model gate failed: " + "; ".join(failed))
        return {
            "name": expected,
            "verified": True,
            "model_checks": [check.name for check in checks],
        }

    def execute_worker_idempotency(context: Mapping[str, Any]) -> Mapping[str, Any]:
        """Enqueue this stage's own probe, replay it, then drain it with the worker job.

        The worker job runs ``--max-jobs 1 --require-job`` and nothing earlier
        in the rehearsal enqueues (the scheduler trigger stays paused), so an
        empty queue must fail it. The stage therefore puts the live gate's
        ``store-ops-materialize`` probe on the queue through the release API
        itself, for the release tenant its own smoke credential resolves to.
        That is the idempotent job the next stage's scheduler run enqueues for
        the same tenant anyway, so running it once earlier changes nothing for
        later stages, and it needs no external provider. Enqueue, idempotent
        replay, terminal state and audit receipts are judged by the gate's own
        ``_check_worker_and_audit``; the drain is the worker job with its
        Terraform args unchanged, so the job still fails when it claims nothing.
        """

        gate = _live_e2e_gate()
        execute_job("staging_worker_job_name", "staging_worker_image", "worker", run=False)
        # Same principal and transport as release_profile_readback: the smoke
        # bearer for the release-bound audience, the API token for Cloud Run.
        smoke_token = token_for(staging_smoke_token_audience(str(outputs["release_id"])))
        api_token = token_for(api_uri)
        redact = gate._redactor(smoke_token, api_token)
        config = staging_live_gate_config(
            outputs,
            release_profile=str(context.get("release_profile") or ""),
            manifest_digest=str(context.get("manifest_digest") or ""),
            bearer_token=smoke_token,
            api_transport_token=api_token,
        )
        correlation_id = _live_gate_correlation_id(config.expected_sha, purpose="worker-idempotency")

        class RequiredJobDrain:
            def drain(self) -> tuple[bool, str]:
                try:
                    execute_job("staging_worker_job_name", "staging_worker_image", "worker")
                except Exception as exc:
                    return False, f"worker job execution failed: {exc}"
                return True, "worker job claimed a required job and completed"

        checks: list[Any] = []
        report: dict[str, Any] = {}
        try:
            api_client, _ = _live_gate_clients(config, correlation_id=correlation_id)
            readiness = api_client.request("GET", "/readiness", authenticated=False)
            provider = gate._as_dict(gate._as_dict(readiness.payload.get("details")).get("provider"))
            gate._check_worker_and_audit(
                http=api_client,
                config=config,
                worker_driver=RequiredJobDrain(),
                correlation_id=correlation_id,
                checks=checks,
                report=report,
                provider=provider,
                monotonic=time.monotonic,
                sleep=time.sleep,
            )
        except Exception as exc:
            # Only the exception type: a message could carry request data.
            raise RuntimeError(f"worker idempotency probe could not run: {type(exc).__name__}") from None
        worker = report.get("worker") if isinstance(report.get("worker"), Mapping) else {}
        failed = [check for check in checks if not check.ok]
        proof = {
            "ok": bool(checks) and not failed,
            "checks": [{"name": check.name, "ok": check.ok} for check in checks],
            "terminal_status": worker.get("terminal_status"),
            "expected_terminal_status": worker.get("expected_terminal_status"),
            "secret_values_redacted": True,
        }
        if proof["ok"]:
            return {
                "success": True,
                "job": str(outputs["staging_worker_job_name"]).strip(),
                "execution": "succeeded",
                "status": "verified",
                "worker_idempotency": proof,
            }
        return {
            "success": False,
            "status": "failed",
            "detail": redact(
                "staging worker idempotency failed: "
                + "; ".join(f"{check.name}: {str(check.detail)[:300]}" for check in failed)
            ),
            "worker_idempotency": proof,
        }

    def execute_live_gate(context: Mapping[str, Any]) -> Mapping[str, Any]:
        """Run the complete canonical live E2E gate against this release.

        The gate judges the admitted profile itself (core-ops: missing models
        truthfully refused; full: the complete model assertions) and, on
        staging, the Web password sign-in journey. The release's admin
        bootstrap job first creates the release-scoped administrator (a no-op
        once it exists) while its live non-secret
        ``ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT`` window is open; once that window
        has closed at live gate UTC, repeat verification verifies the job
        description without re-executing the expired job and signs in directly
        with the rotated password through the same login journey. Any blocker
        fails the stage. Tokens are minted fresh (the earlier stages can
        outlast an ID token); tokens and passwords never leave this function.
        """

        expected = str(context.get("release_profile") or "")
        if expected not in STAGING_RELEASE_PROFILES:
            raise RuntimeError(f"admitted release profile {expected!r} may not run in staging")
        gate = _live_e2e_gate()
        execute_job("staging_worker_job_name", "staging_worker_image", "live gate worker", run=False)
        bootstrap_job, bootstrap_image, bootstrap_egress, bootstrap_payload = describe_verified_job(
            "staging_admin_bootstrap_job_name", "staging_worker_image", "identity bootstrap"
        )
        bootstrap_expires_at = _parse_live_bootstrap_expiry(
            _live_cloud_run_job_env(
                bootstrap_payload,
                "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT",
                field_name="identity bootstrap expiry",
            )
        )
        now_dt = datetime.now(UTC)
        if bootstrap_expires_at <= now_dt:
            bootstrap_proof = {
                "job": bootstrap_job,
                "execution": "skipped_bootstrap_window_expired",
            }
            secret_kinds: tuple[str, ...] = ("sign_in",)
        else:
            bootstrap = execute_job(
                "staging_admin_bootstrap_job_name",
                "staging_worker_image",
                "identity bootstrap",
                verified_job=(bootstrap_job, bootstrap_image, bootstrap_egress),
            )
            bootstrap_proof = {"job": bootstrap["job"], "execution": bootstrap["execution"]}
            secret_kinds = ("initial", "sign_in")
        # Pinned versions of this release's own secrets (validated output
        # handoff); gcloud output is captured, never logged.
        account = outputs["staging_admin_account"]
        passwords = {
            kind: _live_gcloud(
                [
                    "secrets",
                    "versions",
                    "access",
                    str(account[f"{kind}_version"]),
                    f"--secret={account[f'{kind}_secret']}",
                    f"--project={project_id}",
                ],
                gcloud_bin=gcloud_bin,
                timeout=60,
                capture_output=True,
            )
            for kind in secret_kinds
        }
        if not all(passwords.values()):
            raise RuntimeError("release-scoped admin secret readback returned an empty value")
        smoke_audience = staging_smoke_token_audience(str(outputs["release_id"]))
        tokens = {
            name: _live_identity_token(
                audience=audience, operator_identity=operator_identity, gcloud_bin=gcloud_bin
            )
            for name, audience in (
                ("smoke", smoke_audience),
                ("api", api_uri),
            )
        }
        redact = gate._redactor(*tokens.values(), *passwords.values())
        config = staging_live_gate_config(
            outputs,
            release_profile=expected,
            manifest_digest=str(context.get("manifest_digest") or ""),
            bearer_token=tokens["smoke"],
            api_transport_token=tokens["api"],
            admin_password=passwords["sign_in"],
            admin_initial_password=passwords.get("initial", ""),
        )
        correlation_id = _live_gate_correlation_id(config.expected_sha)
        try:
            api_client, web_client = _live_gate_clients(config, correlation_id=correlation_id)
            _, report = gate.evaluate_gate(
                config,
                http=api_client,
                worker_driver=_live_gate_worker_driver(
                    config,
                    job=str(outputs["staging_worker_job_name"]).strip(),
                    region=region,
                    project_id=project_id,
                    gcloud_bin=gcloud_bin,
                ),
                correlation_id=correlation_id,
                now=format_timestamp(now_dt),
                web_http=web_client,
            )
        except Exception as exc:
            # Only the exception type: a message could carry request data.
            raise RuntimeError(f"live E2E gate could not run: {type(exc).__name__}") from None
        proof = staging_live_gate_proof(report)
        if proof["ok"]:
            return {
                "success": True,
                "status": "verified",
                "admin_bootstrap": bootstrap_proof,
                "live_e2e_gate": proof,
            }
        blockers = [
            f"{blocker.get('check')} [{blocker.get('dependency')}]: {str(blocker.get('detail'))[:300]}"
            for blocker in report.get("blockers") or []
            if isinstance(blocker, Mapping)
        ]
        return {
            "success": False,
            "status": "failed",
            "detail": redact("staging live E2E gate failed: " + "; ".join(blockers)),
            "admin_bootstrap": bootstrap_proof,
            "live_e2e_gate": proof,
        }

    def execute_restore_ab(context: Mapping[str, Any]) -> dict[str, Any]:
        """Seed A, back it up, restore into B and judge real SQL run on B.

        Every Cloud SQL step is started asynchronously so its operation id is
        bound into the proof, then waited for and read back: it must be DONE,
        error-free and target exactly its own instance. The SQL readbacks are
        managed CSV exports of one SELECT, so the receipt carries the SQL and
        output hashes, start/end UTC, the gcloud exit code and the timeout.
        Any failure returns the partial proof (with its cleanup list) and no
        pass. ``restore_ab_proof_errors`` is the only pass rule.
        """

        release_id = str(outputs["release_id"])
        source, target = restore_rehearsal_ab_instances(release_id)
        instances = {"source": source, "target": target}
        prefix = f"gs://{str(outputs['staging_data_bucket']).strip()}/rehearsal/{release_id}/restore-ab"
        marker = f"odp-rst-{compute_release_hash(release_id)}-{uuid.uuid4().hex[:16]}"
        manifest_digest = str(context.get("manifest_digest") or "")
        proof: dict[str, Any] = {
            "schema": RESTORE_AB_SCHEMA,
            "status": "failed",
            "release_id": release_id,
            "project_id": project_id,
            "candidate_sha": str(context.get("candidate_sha") or ""),
            "manifest_digest": manifest_digest,
            "source_instance": source,
            "target_instance": target,
            "database": RESTORE_AB_DATABASE,
            "alembic_revision": restore_ab_alembic_revision,
            "marker": marker,
            "backup_id": "",
            "operations": [],
            # Only A's on-demand backup (once taken) and the A/B instances,
            # each added with the creation identity it was read back with, so
            # a later same-name instance is never deleted from this receipt.
            "cleanup": [],
            "secret_values_redacted": True,
        }

        def now_utc() -> str:
            return format_timestamp(datetime.now(UTC))

        def sql_operation(
            step: str,
            argv: Sequence[str],
            *,
            operation_type: str,
            instance: str,
            timeout: int = RESTORE_AB_OPERATION_TIMEOUT_SECONDS,
        ) -> dict[str, Any]:
            entry: dict[str, Any] = {"step": step, "target": instance, "started_at": now_utc()}
            proof["operations"].append(entry)
            name = _submit_cloud_sql_operation(argv, project_id=project_id, gcloud_bin=gcloud_bin)
            entry["operation"] = name
            operation = _await_cloud_sql_operation(
                name, project_id=project_id, gcloud_bin=gcloud_bin, timeout=timeout,
            )
            backup_context = operation.get("backupContext")
            entry.update(
                status=str(operation.get("status") or ""),
                operation_type=str(operation.get("operationType") or ""),
                target_id=str(operation.get("targetId") or ""),
                target_project=str(operation.get("targetProject") or ""),
                error=bool(operation.get("error")),
                ended_at=now_utc(),
            )
            if isinstance(backup_context, Mapping) and backup_context.get("backupId") is not None:
                entry["backup_id"] = str(backup_context.get("backupId"))
            if not _cloud_sql_operation_matches(
                operation, operation_type=operation_type, instance=instance, project_id=project_id,
            ):
                raise RuntimeError(
                    f"{step}: operation {name} reads back {entry['status'] or 'no status'}/"
                    f"{entry['operation_type'] or 'no type'} on {entry['target_id'] or 'no target'}"
                    f"{' with an error' if entry['error'] else ''}; expected DONE/{operation_type} on {instance}"
                )
            return entry

        def import_sql(step: str, sql: str) -> None:
            uri = f"{prefix}/{step}-{marker}.sql"
            with tempfile.TemporaryDirectory() as scratch:
                local = Path(scratch) / f"{step}.sql"
                local.write_text(sql, encoding="utf-8")
                _live_gcloud(["storage", "cp", str(local), uri, "--quiet"], gcloud_bin=gcloud_bin, timeout=300)
            proof[f"{step}_sql_sha256"] = hashlib.sha256(sql.encode()).hexdigest()
            sql_operation(
                step,
                ["sql", "import", "sql", source, uri, f"--database={RESTORE_AB_DATABASE}"],
                operation_type="IMPORT",
                instance=source,
            )

        def sql_readback(role: str) -> None:
            instance = instances[role]
            step = f"{role}_readback"
            query = restore_ab_readback_sql(marker)
            uri = f"{prefix}/{step}-{marker}.csv"
            readback: dict[str, Any] = {
                "instance": instance,
                "database": RESTORE_AB_DATABASE,
                "output_uri": uri,
                "sql_sha256": hashlib.sha256(query.encode()).hexdigest(),
                "timeout_seconds": RESTORE_AB_SQL_TIMEOUT_SECONDS,
                "timed_out": False,
                "exit_code": None,
                "started_at": now_utc(),
            }
            proof[step] = readback
            try:
                entry = sql_operation(
                    step,
                    [
                        "sql", "export", "csv", instance, uri,
                        f"--database={RESTORE_AB_DATABASE}", f"--query={query}",
                    ],
                    operation_type="EXPORT",
                    instance=instance,
                    timeout=RESTORE_AB_SQL_TIMEOUT_SECONDS,
                )
                readback["operation"] = entry["operation"]
                # The exact object bytes are hashed; parsing reads the same text.
                output = _live_gcloud(
                    ["storage", "cat", uri],
                    gcloud_bin=gcloud_bin,
                    timeout=RESTORE_AB_SQL_TIMEOUT_SECONDS,
                    raw_output=True,
                )
            except GcloudExitError as exc:
                readback.update(exit_code=exc.returncode, ended_at=now_utc())
                raise
            except subprocess.TimeoutExpired:
                readback.update(timed_out=True, ended_at=now_utc())
                raise
            readback.update(
                exit_code=0,
                ended_at=now_utc(),
                output_sha256=hashlib.sha256(output.encode()).hexdigest() if output else "",
                result=_restore_ab_parse_readback(output),
            )

        errors: list[str] = []
        try:
            digest_prefix = str(labels.get("manifest_digest_prefix") or "")
            if not digest_prefix or not manifest_digest.removeprefix("sha256:").startswith(digest_prefix):
                raise RuntimeError("the admitted manifest digest does not match this release's Terraform labels")
            listed = _live_gcloud(
                ["sql", "instances", "list", f"--project={project_id}", "--format=value(name)"],
                gcloud_bin=gcloud_bin,
                capture_output=True,
            ).split()
            others = sorted(
                name for name in listed if name.startswith(RESTORE_AB_INSTANCE_PREFIX) and name not in (source, target)
            )
            if others:
                raise RuntimeError(f"at most the two A/B instances may exist; also found {', '.join(others)}")
            proof["instances"] = {}
            for role, name in instances.items():
                payload = _live_gcloud_json(
                    ["sql", "instances", "describe", name, f"--project={project_id}"],
                    what=f"restore rehearsal {role} instance {name}",
                    gcloud_bin=gcloud_bin,
                )
                settings = payload.get("settings") if isinstance(payload.get("settings"), Mapping) else {}
                create_time = str(payload.get("createTime") or "")
                if payload.get("name") == name and payload.get("project") == project_id and create_time:
                    proof["cleanup"].append({"kind": "sql_instance", "name": name, "create_time": create_time})
                proof["instances"][role] = {
                    "name": name,
                    "create_time": create_time,
                    "state": str(payload.get("state") or ""),
                    "availability_type": str(settings.get("availabilityType") or ""),
                    "tier": str(settings.get("tier") or ""),
                    "disk_gb": str(settings.get("dataDiskSizeGb") or ""),
                    "database_version": str(payload.get("databaseVersion") or ""),
                    # Needs object access to the release bucket for import/export.
                    "service_account": str(payload.get("serviceAccountEmailAddress") or ""),
                }
                instance_errors = restore_ab_instance_errors(
                    payload, name=name, project_id=project_id, region=region
                )
                if instance_errors:
                    raise RuntimeError("; ".join(instance_errors))
            sql_operation(
                "create_database",
                ["sql", "databases", "create", RESTORE_AB_DATABASE, f"--instance={source}"],
                operation_type="CREATE_DATABASE",
                instance=source,
            )
            import_sql("seed_fixture", restore_ab_fixture_sql(marker, restore_ab_alembic_revision))
            sql_readback("source")
            backup = sql_operation(
                "backup",
                ["sql", "backups", "create", f"--instance={source}", f"--description=odp-restore-ab {marker}"],
                operation_type="BACKUP_VOLUME",
                instance=source,
            )
            backup_id = str(backup.get("backup_id") or "")
            if not _SQL_BACKUP_ID_PATTERN.fullmatch(backup_id):
                raise RuntimeError("backup operation did not read back an on-demand backup id")
            proof["backup_id"] = backup_id
            proof["cleanup"].insert(0, {"kind": "sql_backup", "instance": source, "backup_id": backup_id})
            import_sql("diverge_source", restore_ab_divergence_sql(marker))
            sql_operation(
                "restore",
                [
                    "sql", "backups", "restore", backup_id,
                    f"--restore-instance={target}", f"--backup-instance={source}",
                ],
                operation_type="RESTORE_VOLUME",
                instance=target,
            )
            sql_readback("target")
            errors = restore_ab_proof_errors(
                proof,
                release_id=release_id,
                project_id=project_id,
                alembic_revision=restore_ab_alembic_revision,
            )
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            errors = [f"{type(exc).__name__}: {exc}"]
        if errors:
            return {
                "success": False,
                "status": "failed",
                "detail": "isolated A->B restore rehearsal failed: " + "; ".join(errors),
                "restore_ab": proof,
            }
        proof["status"] = "verified"
        proof["binding_sha256"] = hashlib.sha256(
            json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {"success": True, "status": "verified", "restore_ab": proof}

    def execute(stage_name: str, _context: Mapping[str, Any]) -> Mapping[str, Any]:
        # Worker and SQL stages can outlast an ID token. Reuse credentials
        # only within this stage, never across a long-running rehearsal.
        token_cache.clear()
        ensure_release_identities_exist()
        if stage_name == "db_expand_migration":
            return execute_job("staging_migration_job_name", "staging_worker_image", "migration")
        if stage_name == "data_platform_snapshot":
            health = endpoint("/platform/health")
            checkpoint = _context.get("snapshot_import")
            if checkpoint is None:
                return health
            target = checkpoint["target"]
            readback = execute_job(
                "staging_migration_job_name", "staging_worker_image", "snapshot database readback",
                args=(
                    "product_ops/deployment/cloud_run_job_entrypoint.py", "snapshot-readback",
                    f"--release-id={checkpoint['release_id']}", f"--candidate-sha={checkpoint['candidate_sha']}",
                    f"--project-id={project_id}", f"--runtime-service-account={operator_identity}",
                    f"--data-contract-digest={checkpoint['data_contract_digest']}",
                    f"--database={target['staging_database_name']}",
                    f"--database-user={target['staging_database_user']}", f"--tenant={target['staging_tenant_id']}",
                    *(f"--rows={table}={count}" for table, count in sorted(checkpoint["copy_counts"].items())),
                ),
            )
            return {**health, "snapshot_readback": readback}
        if stage_name == "api_web_authenticated_smoke":
            execute_service("staging_api_service_name", "staging_api_image", "API")
            execute_service("staging_web_service_name", "staging_web_image", "Web")
            endpoint("/platform/health")
            endpoint("/platform/version")
            profile_proof = release_profile_readback(_context)
            return {**web_operator_requires_login(), "release_profile": profile_proof}
        if stage_name == "web_custom_domain":
            return web_custom_domain()
        if stage_name == "worker_idempotency":
            return execute_worker_idempotency(_context)
        if stage_name == "scheduler_oneshot":
            trigger_state = _live_gcloud(
                [
                    "scheduler",
                    "jobs",
                    "describe",
                    str(outputs["staging_scheduler_trigger_name"]).strip(),
                    f"--location={region}",
                    f"--project={project_id}",
                    "--format=value(state)",
                ],
                gcloud_bin=gcloud_bin,
                capture_output=True,
            ).upper()
            if trigger_state != "PAUSED":
                raise RuntimeError(
                    "release-scoped scheduler trigger is not paused during rehearsal"
                )
            scheduler = execute_job("staging_scheduler_job_name", "staging_scheduler_image", "scheduler")
            # Drain what the scheduler just enqueued (store-ops-materialize and
            # the rest), as deploy_cloud_run_waji.sh does after its one-shot
            # scheduler run. Left on the queue, the materialization never runs:
            # the operator bootstrap stays unavailable and the work blocks the
            # live E2E gate's queue. The release worker job's Terraform args
            # (--max-jobs 1 --require-job) serve the idempotency probe, so this
            # execution overrides them; execute_job reads back the worker image
            # and ALL_TRAFFIC egress before it runs anything.
            drain = execute_job(
                "staging_worker_job_name",
                "staging_worker_image",
                "scheduler drain worker",
                args=STAGING_SCHEDULER_DRAIN_WORKER_ARGS,
            )
            return {
                **scheduler,
                "worker_drain": {
                    "job": drain["job"],
                    "image_digest": drain["image_digest"],
                    "egress": drain["egress"],
                    "execution": drain["execution"],
                    "args": list(STAGING_SCHEDULER_DRAIN_WORKER_ARGS),
                },
            }
        if stage_name == "backup_restore_drill":
            if not cloud_sql_instance:
                raise RuntimeError("backup/restore rehearsal requires the protected Cloud SQL foundation input")
            bucket = str(outputs["staging_data_bucket"]).strip()
            database = str(outputs["staging_database_name"]).strip()
            # Non-empty by construction: the executor refuses outputs without it.
            database_user = str(outputs["staging_database_user"]).strip()
            backup_uri = f"gs://{bucket}/rehearsal/{outputs['release_id']}/database.sql"
            _live_gcloud(
                [
                    "sql",
                    "export",
                    "sql",
                    cloud_sql_instance,
                    backup_uri,
                    f"--database={database}",
                    f"--project={project_id}",
                    # The drill restores into the same release database, so
                    # the dump drops each object before recreating it.
                    "--clean",
                    "--if-exists",
                    "--quiet",
                ],
                gcloud_bin=gcloud_bin,
            )
            _live_gcloud(
                [
                    "sql",
                    "import",
                    "sql",
                    cloud_sql_instance,
                    backup_uri,
                    f"--database={database}",
                    # The dump was taken with --clean, so the restore must run
                    # as the release user that owns every object; the instance
                    # default user is refused ("permission denied for schema").
                    f"--user={database_user}",
                    f"--project={project_id}",
                    "--quiet",
                ],
                gcloud_bin=gcloud_bin,
            )
            _live_gcloud(["storage", "rm", backup_uri, "--quiet"], gcloud_bin=gcloud_bin)
            drill = {
                "success": True,
                "backup_uri": backup_uri,
                "restore": "succeeded",
                "secret_values_redacted": True,
            }
            if not restore_ab_alembic_revision:
                return drill
            return {**drill, **execute_restore_ab(_context)}
        if stage_name == "rollback_rehearsal":
            def describe_traffic(service_name: str) -> list[Mapping[str, Any]]:
                payload = _live_cloud_run_description(
                    "service",
                    service_name,
                    project_id=project_id,
                    region=region,
                    gcloud_bin=gcloud_bin,
                )
                status = payload.get("status")
                traffic = status.get("traffic") if isinstance(status, Mapping) else None
                if not isinstance(traffic, list) or not traffic:
                    raise RuntimeError(f"{service_name} rollback target is missing")
                if not all(isinstance(entry, Mapping) for entry in traffic):
                    raise RuntimeError(f"{service_name} traffic allocation is malformed")
                return traffic

            def normalize_traffic(
                service_name: str, traffic: Sequence[Mapping[str, Any]]
            ) -> dict[str, int]:
                revisions: dict[str, int] = {}
                for entry in traffic:
                    revision = str(entry.get("revisionName") or entry.get("revision") or "").strip()
                    if not revision:
                        raise RuntimeError(f"{service_name} rollback target is not pinned to a revision")
                    if entry.get("percent") is None and str(entry.get("tag") or "").strip():
                        # gcloud omits percent on a tag-only route (such as the
                        # rehearsal probe after restore); it serves no traffic.
                        continue
                    try:
                        percent = int(entry.get("percent"))
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError(f"{service_name} traffic percentage is invalid") from exc
                    if not 0 <= percent <= 100 or revision in revisions:
                        raise RuntimeError(f"{service_name} traffic allocation is malformed")
                    revisions[revision] = percent
                if sum(revisions.values()) != 100 or not any(revisions.values()):
                    raise RuntimeError(f"{service_name} rollback target is missing")
                return revisions

            cloud_run = _LiveCloudRunV2Services(
                project_id=project_id, region=region, gcloud_bin=gcloud_bin
            )

            def pinned_traffic(
                revisions: Mapping[str, int], *, probe_revision: str = "", probe_percent: int = 0
            ) -> list[dict[str, Any]]:
                # Every v2 route is pinned to a named revision: a LATEST route
                # would hand the freshly created probe the approved traffic.
                routes: list[dict[str, Any]] = [
                    {"type": _CLOUD_RUN_V2_REVISION_TARGET, "revision": revision, "percent": percent}
                    for revision, percent in revisions.items()
                    if percent and revision != probe_revision
                ]
                if probe_revision:
                    routes.append(
                        {
                            "type": _CLOUD_RUN_V2_REVISION_TARGET,
                            "revision": probe_revision,
                            "percent": probe_percent,
                            "tag": _ROLLBACK_PROBE_TAG,
                        }
                    )
                return routes

            def update_traffic(
                service_name: str, revisions: Mapping[str, int], *, probe_revision: str, probe_percent: int
            ) -> None:
                cloud_run.patch(
                    service_name,
                    {
                        "traffic": pinned_traffic(
                            revisions, probe_revision=probe_revision, probe_percent=probe_percent
                        )
                    },
                    update_mask="traffic",
                )

            def serving(revisions: Mapping[str, int]) -> dict[str, int]:
                return {revision: percent for revision, percent in revisions.items() if percent}

            rollback_proofs: list[dict[str, Any]] = []
            candidate_sha = str(labels.get("candidate_sha", ""))[:8]
            revision_suffix = f"rb-{compute_release_hash(str(outputs['release_id']))}-{candidate_sha}"
            rollback_services = (
                ("staging_api_service_name", "staging_api_image", False),
                ("staging_web_service_name", "staging_web_image", True),
            )
            # Check every service before the first one is mutated, so a web
            # name that cannot carry the tag or the probe revision never leaves
            # the API mid-rehearsal.
            for service_key, _image_key, _is_web in rollback_services:
                service_name = str(outputs[service_key]).strip()
                if len(service_name) + len(_ROLLBACK_PROBE_TAG) > _CLOUD_RUN_TAG_AND_SERVICE_MAX:
                    raise RuntimeError(
                        f"{service_name} is too long for the rollback probe tag "
                        f"(Cloud Run caps tag plus service name at {_CLOUD_RUN_TAG_AND_SERVICE_MAX})"
                    )
                if len(service_name) + 1 + len(revision_suffix) > _CLOUD_RUN_REVISION_NAME_MAX:
                    raise RuntimeError(
                        f"{service_name} is too long for the rollback probe revision "
                        f"(Cloud Run caps revision names at {_CLOUD_RUN_REVISION_NAME_MAX})"
                    )
            for service_key, image_key, is_web in rollback_services:
                service_name = str(outputs[service_key]).strip()
                expected_image = str(outputs[image_key]).strip()
                probe_revision = f"{service_name}-{revision_suffix}"
                # The pre-existing non-zero allocation is the approved rollback
                # target. It must be pinned and complete before any rehearsal
                # mutation is attempted; an absent target fails closed.
                approved_traffic = normalize_traffic(service_name, describe_traffic(service_name))
                baseline_revisions = set(approved_traffic)
                if probe_revision in baseline_revisions:
                    raise RuntimeError(f"{service_name} rollback rehearsal target is not distinct")
                live_service = cloud_run.get(service_name)
                template = live_service.get("template")
                if not isinstance(template, Mapping):
                    raise RuntimeError(f"{service_name} Cloud Run v2 template readback is missing")
                actual_image = _live_cloud_run_field(
                    live_service,
                    (("template", "containers", 0, "image"),),
                    field_name=f"{service_name} v2 template image",
                )
                if actual_image != expected_image:
                    raise RuntimeError(
                        f"{service_name} image readback does not match its immutable Terraform output"
                    )
                traffic_switch_attempted = False
                try:
                    # The probe is the same template as a new named revision
                    # behind the rb tag at 0%; the approved allocation is
                    # pinned unchanged in the same update.
                    cloud_run.patch(
                        service_name,
                        {
                            "template": {**template, "revision": probe_revision},
                            "traffic": pinned_traffic(approved_traffic, probe_revision=probe_revision),
                        },
                        update_mask="template,traffic",
                        force_new_revision=True,
                    )
                    probe_entries = [
                        entry
                        for entry in describe_traffic(service_name)
                        if str(entry.get("tag") or "").strip() == _ROLLBACK_PROBE_TAG
                    ]
                    if len(probe_entries) != 1:
                        raise RuntimeError(f"{service_name} rollback rehearsal revision is missing")
                    tagged_revision = str(
                        probe_entries[0].get("revisionName") or probe_entries[0].get("revision") or ""
                    ).strip()
                    if tagged_revision != probe_revision:
                        raise RuntimeError(f"{service_name} rollback rehearsal target is not distinct")
                    # A timeout or API error cannot prove the remote switch
                    # did not commit. Arm restoration before issuing it.
                    traffic_switch_attempted = True
                    update_traffic(service_name, {}, probe_revision=probe_revision, probe_percent=100)
                    # A finished operation is not an allocation receipt. The
                    # health probe only proves the rehearsal target once the
                    # remote readback serves every request from the probe;
                    # zero-percent and tag-only routes may remain listed.
                    try:
                        switched = normalize_traffic(service_name, describe_traffic(service_name))
                    except Exception as exc:
                        raise RuntimeError(
                            f"{service_name} rollback rehearsal switch readback failed: {type(exc).__name__}"
                        ) from exc
                    if switched.get(probe_revision) != 100:
                        raise RuntimeError(
                            f"{service_name} rollback rehearsal switch readback does not serve the probe revision"
                        )
                    if is_web:
                        health_readback = web_operator_requires_login()
                    else:
                        health_readback = endpoint("/platform/health")
                finally:
                    if traffic_switch_attempted:
                        try:
                            update_traffic(
                                service_name, approved_traffic, probe_revision=probe_revision, probe_percent=0
                            )
                            # Read back on failure paths too: a finished restore
                            # operation alone does not prove recovery.
                            restored = normalize_traffic(service_name, describe_traffic(service_name))
                        except Exception as exc:
                            raise RuntimeError(
                                f"{service_name} rollback target restore failed: {type(exc).__name__}"
                            ) from exc
                        if serving(restored) != serving(approved_traffic):
                            raise RuntimeError(
                                f"{service_name} rollback target readback does not match the approved allocation"
                            )
                rollback_proofs.append(
                    {
                        "service": service_name,
                        "rollback_target": sorted(approved_traffic),
                        "rehearsal_revision": probe_revision,
                        "health_readback": health_readback.get("status", "verified"),
                        "traffic_pointer": "rollback_target_restored_and_read_back",
                        "restore": "succeeded",
                    }
                )
            return {
                "success": True,
                "traffic_pointer": "rollback_target_restored_and_read_back",
                "restore": "succeeded",
                "rollback_targets": rollback_proofs,
            }
        if stage_name == "public_egress_denied_probe":
            return execute_public_egress_probe()
        if stage_name == "external_providers_disabled_readback":
            return external_providers_disabled_readback(_context)
        if stage_name == "live_e2e_gate":
            return execute_live_gate(_context)
        raise RuntimeError(f"Unknown staging rehearsal stage: {stage_name}")

    return execute


def verify_ephemeral_staging(
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    project_id: str,
    *,
    region: str = "asia-east1",
    worker_image: str = "",
    scheduler_image: str = "",
    state_dir: Path | str = DEFAULT_EPHEMERAL_STATE_DIR,
    dry_run: bool = False,
    stage_executor: Callable[
        [str, Mapping[str, Any]], bool | Mapping[str, Any]
    ] | None = None,
    now: datetime | None = None,
    receipt_path: Path | str | None = None,
    operator_identity: str = "",
    lifecycle_outputs: Mapping[str, Any] | None = None,
    remote_state_verified: bool = False,
    release_profile: str = "",
    admitted_manifest_path: Path | None = None,
    restore_ab_alembic_revision: str = "",
) -> StagingLifecycleReceipt:
    """Execute the 11-stage rehearsal verification on ephemeral staging resources.

    Guarantees:
    1. Rehearses DB expand migration, checks data-platform health and verifies
       materialization of any admitted snapshot,
       authenticated API/Web smoke, the Web custom domain (load balancer
       backend, DNS, managed certificate, HTTPS), worker idempotency, scheduler one-shot,
       backup/restore drill, rollback target reversal, public egress denial,
       external-sources disabled readback, and the complete live E2E gate
       held to the admitted release profile.
    2. Enforces release-scoped least-privilege identity; explicitly rejects
       impersonation of dev smoke operator.
    3. Produces secret-free receipts with secret_values_redacted=True.
    4. Third-party sources remain disabled and egress default-deny.
    """
    now_dt = now or datetime.now(UTC)
    errors: list[str] = []

    if not RELEASE_ID_PATTERN.fullmatch(release_id):
        errors.append(f"Invalid release_id format: {release_id!r}")
    if not CANDIDATE_SHA_PATTERN.fullmatch(candidate_sha):
        errors.append(f"Invalid candidate_sha format: {candidate_sha!r}")
    if not SHA256_DIGEST_PATTERN.fullmatch(manifest_digest):
        errors.append(f"Invalid manifest_digest format: {manifest_digest!r}")
    if not PROJECT_ID_PATTERN.fullmatch(project_id):
        errors.append(f"Invalid project_id format: {project_id!r}")

    manifest, manifest_errors = _load_admitted_staging_manifest(
        admitted_manifest_path, release_id=release_id, candidate_sha=candidate_sha,
        manifest_digest=manifest_digest, release_profile=release_profile, dry_run=dry_run,
        action="verification",
    )
    errors.extend(manifest_errors)
    manifest_bound = manifest is not None
    snapshot: Mapping[str, Any] = (manifest or {}).get("data_snapshot") or {}
    requires_live_snapshot = not dry_run and bool(snapshot)

    names = get_ephemeral_resource_names(release_id, project_id)
    sa_runtime = f"{names['sa_runtime']}@{project_id}.iam.gserviceaccount.com"
    sa_web = f"{names['sa_web']}@{project_id}.iam.gserviceaccount.com"

    state_errors: list[str] = []
    state_marker: dict[str, Any] | None = None
    if not dry_run:
        errors.extend(
            validate_staging_outputs(
                lifecycle_outputs,
                release_id=release_id,
                candidate_sha=candidate_sha,
                manifest_digest=manifest_digest,
                project_id=project_id,
                worker_image=worker_image,
                scheduler_image=scheduler_image,
            )
        )
        if lifecycle_outputs:
            sa_runtime = str(lifecycle_outputs.get("staging_runtime_service_account", "")).strip()
            sa_web = str(lifecycle_outputs.get("staging_web_service_account", "")).strip()
            if requires_live_snapshot and release_profile == "full" and not staging_audit_worm_readback_verified(
                lifecycle_outputs.get("staging_audit_worm"), release_id=release_id, staging_runtime_sa=sa_runtime,
            ):
                errors.append("Full Staging snapshot requires the release-scoped audit WORM binding.")
        state_marker, _, state_errors = _load_live_state_for_release(
            release_id,
            Path(state_dir),
            remote_state_verified=remote_state_verified,
        )
        errors.extend(state_errors)
        if state_marker is not None and lifecycle_outputs is not None:
            marker_outputs = state_marker.get("outputs")
            if not isinstance(marker_outputs, Mapping):
                errors.append(
                    "Live lifecycle state has no authoritative Terraform output handoff."
                )
            elif dict(marker_outputs) != dict(lifecycle_outputs):
                errors.append(
                    "Terraform output handoff does not match the output handoff persisted at create time."
                )
        if not operator_identity.strip():
            errors.append(
                "Live staging verification requires the release-scoped operator identity from Terraform outputs."
            )
        elif lifecycle_outputs and operator_identity.strip() != sa_runtime:
            errors.append(
                "Staging smoke operator must exactly match staging_runtime_service_account from Terraform outputs."
            )
        if stage_executor is None:
            errors.append(
                "Non-dry-run staging verification requires the authoritative live stage executor."
            )
        if release_profile not in STAGING_RELEASE_PROFILES:
            errors.append(
                "Live staging verification requires the admitted manifest's release profile "
                f"({list(STAGING_RELEASE_PROFILES)}); got {release_profile!r}."
            )

    # Identity boundary: staging smoke proof must use release-scoped least-privilege identity,
    # and must not impersonate dev smoke operator.
    if operator_identity:
        if any(dev_token in operator_identity.lower() for dev_token in ("dev-smoke", "dev_smoke", "operator-dev")):
            errors.append(
                f"Staging verification rejected dev smoke operator identity impersonation: {operator_identity!r}. "
                f"Must use release-scoped identity {sa_runtime!r}."
            )

    stages_results: list[dict[str, Any]] = []
    preflight_verified = not errors
    if preflight_verified:
        snapshot_import = (state_marker or {}).get("snapshot_import")
        imported_snapshot = requires_live_snapshot and _import_checkpoint_matches(
            snapshot_import, snapshot=snapshot, release_id=release_id, candidate_sha=candidate_sha,
            manifest_digest=manifest_digest, outputs=lifecycle_outputs or {},
            require_forecast=release_profile == "full",
        )
        stage_context = {
            "release_id": release_id,
            "candidate_sha": candidate_sha,
            "manifest_digest": manifest_digest,
            "project_id": project_id,
            "region": region,
            "worker_image": worker_image,
            "scheduler_image": scheduler_image,
            "database_name": names["database_name"],
            "bucket_name": names["bucket_name"],
            "sa_runtime": sa_runtime,
            "sa_web": sa_web,
            "jobs_topic": names["jobs_topic"],
            "scheduler_job": names["scheduler_job"],
            "dry_run": dry_run,
            "lifecycle_outputs": dict(lifecycle_outputs) if lifecycle_outputs else {},
            "release_profile": release_profile,
            "snapshot_import": snapshot_import if imported_snapshot else None,
        }

        web_domain_verified = False
        verified_w3 = False
        require_w3_before_domain = not dry_run and bool(restore_ab_alembic_revision)
        require_rehearsal_before_domain = require_w3_before_domain or (not dry_run and release_profile == "full")
        stage_names = list(REHEARSAL_STAGE_NAMES)
        if require_rehearsal_before_domain:
            stage_names.remove("web_custom_domain")
            stage_names.insert(stage_names.index("live_e2e_gate"), "web_custom_domain")
        for stage_name in stage_names:
            stage_success = True
            stage_detail = f"Stage {stage_name} passed verification for {release_id}"
            stage_proof: dict[str, Any] = {}
            if (stage_name == "web_custom_domain" and require_rehearsal_before_domain
                    and (errors or (require_w3_before_domain and not verified_w3))):
                stage_success = False
                stage_detail = "Staging domain attachment requires successful earlier rehearsal stages."
                errors.append(f"Stage {stage_name} failed. {stage_detail}")
            elif stage_executor is not None and stage_name == "live_e2e_gate" and not web_domain_verified:
                stage_success = False
                stage_detail = "Live E2E requires a verified custom domain for this release before signing in."
                errors.append(f"Stage {stage_name} failed. {stage_detail}")
            elif stage_executor is not None:
                try:
                    stage_result = stage_executor(stage_name, stage_context)
                    if isinstance(stage_result, Mapping):
                        if "success" not in stage_result:
                            stage_success = False
                            stage_detail = (
                                f"Stage {stage_name} returned no explicit authoritative success result."
                            )
                            errors.append(f"Stage {stage_name} returned an incomplete result.")
                        else:
                            stage_success = bool(stage_result["success"])
                        stage_detail = str(stage_result.get("detail") or stage_detail)
                        # Only the live executor's secret-free proof fields may
                        # cross the receipt boundary. Never serialize an
                        # arbitrary callback mapping into a publishable receipt.
                        for key in (
                            "service",
                            "job",
                            "image_digest",
                            "egress",
                            "execution",
                            "endpoint",
                            "status",
                            "backup_uri",
                            "restore",
                            "traffic_pointer",
                            "probe",
                            "rollback_target",
                            "rehearsal_revision",
                            "health_readback",
                            "rollback_targets",
                            "release_profile",
                            "worker_idempotency",
                            "custom_domain",
                            "admin_bootstrap",
                            "live_e2e_gate",
                            "restore_ab",
                            "snapshot_readback",
                        ):
                            if key in stage_result:
                                stage_proof[key] = stage_result[key]
                    else:
                        stage_success = bool(stage_result)
                    if not stage_success:
                        # A failing stage may name its own blockers (the live
                        # gate does, already redacted); otherwise stay generic.
                        failure_detail = (
                            str(stage_result.get("detail") or "").strip()
                            if isinstance(stage_result, Mapping)
                            else ""
                        )
                        stage_detail = failure_detail or f"Stage {stage_name} failed verification."
                        errors.append(
                            f"Stage {stage_name} failed." + (f" {failure_detail}" if failure_detail else "")
                        )
                except Exception as exc:
                    stage_success = False
                    stage_detail = f"Stage {stage_name} raised exception: {type(exc).__name__}"
                    errors.append(f"Stage {stage_name} error: {type(exc).__name__}: {exc}")

            if stage_name == "web_custom_domain":
                web_domain_verified = stage_success
            if stage_name == "backup_restore_drill" and require_w3_before_domain:
                restore_ab = stage_proof.get("restore_ab")
                verified_w3 = (
                    stage_success and isinstance(restore_ab, Mapping)
                    and restore_ab.get("status") == "verified"
                    and restore_ab.get("alembic_revision") == restore_ab_alembic_revision
                )

            if stage_name == "data_platform_snapshot":
                readback = stage_proof.get("snapshot_readback")
                snapshot_verified = (
                    stage_success and imported_snapshot and isinstance(readback, Mapping)
                    and readback.get("success") is True and readback.get("execution") == "succeeded"
                    and readback.get("job") == (lifecycle_outputs or {}).get("staging_migration_job_name")
                    and readback.get("image_digest") == worker_image and readback.get("egress") == "ALL_TRAFFIC"
                )
                stage_proof["data_snapshot"] = {
                    "manifest_digest": manifest_digest if manifest_bound else None,
                    "snapshot_id": snapshot.get("id"),
                    "object_generation": snapshot.get("object_generation"),
                    "content_sha256": snapshot.get("content_sha256"),
                    "data_contract_digest": snapshot.get("data_contract_digest"),
                    "materialization_verified": snapshot_verified,
                }
                if snapshot_verified:
                    stage_proof["data_snapshot"]["sql_import_operation"] = snapshot_import["operation"]
                    stage_proof["data_snapshot"]["staging_object_generation"] = snapshot_import["destination_generation"]
                    stage_proof["data_snapshot"]["staging_tenant_id"] = snapshot_import["target"]["staging_tenant_id"]
                    stage_detail = "Imported snapshot and the same release's database, schema, and contract were verified."
                elif stage_success and requires_live_snapshot:
                    stage_success = False
                    stage_detail = "The admitted snapshot requires materialization and contract readback."
                    errors.append(f"Stage {stage_name} failed. {stage_detail}")
                elif stage_success:
                    stage_detail = (
                        "Dry-run snapshot stage. Materialization is unverified."
                        if dry_run
                        else "Data-platform health check passed. Snapshot materialization is unverified."
                    )


            target_key = (
                "staging_database_name"
                if "db" in stage_name
                else "staging_data_bucket"
                if "snapshot" in stage_name
                else "staging_runtime_service_account"
            )
            output_target = (
                str(lifecycle_outputs.get(target_key, "")).strip()
                if isinstance(lifecycle_outputs, Mapping)
                else ""
            )
            stage_receipt = {
                "stage": stage_name,
                "success": stage_success,
                "status": "passed" if stage_success else "failed",
                "details": stage_detail,
                "target_resource": output_target
                or names.get(
                    "database_name"
                    if "db" in stage_name
                    else "bucket_name"
                    if "snapshot" in stage_name
                    else "sa_runtime"
                ),
            }
            if stage_proof:
                stage_receipt["proof"] = stage_proof
            stages_results.append(stage_receipt)
            if stage_name == "data_platform_snapshot" and requires_live_snapshot and not stage_success:
                # Keep the current staging domain on its verified release.
                break

    success = len(errors) == 0
    receipt = StagingLifecycleReceipt(
        action="verify",
        release_id=release_id,
        candidate_sha=candidate_sha,
        manifest_digest_prefix=manifest_digest.replace("sha256:", "")[:16],
        success=success,
        timestamp=format_timestamp(now_dt),
        resources=stages_results,
        errors=errors,
        remediation_required=not success,
        remediation_notes=(
            "Staging rehearsal verification completed successfully."
            if success
            else f"Rehearsal verification failed with {len(errors)} errors."
        ),
        metadata={
            "dry_run": dry_run,
            "secret_values_redacted": True,
            "external_sources_expected_enabled": [],
            "public_egress": "default_deny",
            "identity_scope": "release_scoped_least_privilege",
            "staging_runtime_sa": sa_runtime,
            "staging_web_sa": sa_web,
            "stages_count": len(stages_results),
            "remote_state_verified": remote_state_verified,
        },
    )

    if receipt_path:
        out_path = Path(receipt_path).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")

    if not dry_run and lifecycle_outputs and preflight_verified:
        _write_lifecycle_state(
            release_id,
            Path(state_dir),
            status="verified" if receipt.success else "verification_failed",
            identity={
                "release_id": release_id,
                "project_id": project_id,
                "region": region,
                "candidate_sha": candidate_sha,
                "manifest_digest": manifest_digest,
                "worker_image": worker_image,
                "scheduler_image": scheduler_image,
                "owner_task_id": str(
                    lifecycle_outputs.get("resource_labels", {}).get("owner_task", "")
                    if isinstance(lifecycle_outputs.get("resource_labels"), Mapping)
                    else ""
                ),
            },
            outputs=lifecycle_outputs,
            snapshot_import=(state_marker or {}).get("snapshot_import"),
        )

    return receipt


def hold_ephemeral_staging(
    release_id: str,
    project_id: str,
    owner_task_id: str,
    reason: str,
    *,
    ttl_hours: int = DEFAULT_TTL_HOURS,
    state_dir: Path | str = DEFAULT_EPHEMERAL_STATE_DIR,
    created_at: datetime | None = None,
    now: datetime | None = None,
    receipt_path: Path | str | None = None,
    require_live_state: bool = True,
    remote_state_verified: bool = False,
) -> StagingLifecycleReceipt:
    """Record hold / retention of ephemeral staging resources for debugging upon failure.

    Policy:
    - Retains failed staging environments up to TTL (default 24h) for forensic inspection.
    - Requires owner_task_id and documented reason.
    - Outputs secret-free hold receipt.
    """
    now_dt = now or datetime.now(UTC)
    errors: list[str] = []

    if not RELEASE_ID_PATTERN.fullmatch(release_id):
        errors.append(f"Invalid release_id format: {release_id!r}")
    if not PROJECT_ID_PATTERN.fullmatch(project_id):
        errors.append(f"Invalid project_id format: {project_id!r}")
    if not owner_task_id or not TASK_ID_PATTERN.fullmatch(owner_task_id):
        errors.append(f"Invalid owner_task_id format: {owner_task_id!r}")
    if not reason or not reason.strip():
        errors.append("Hold requires a non-empty documented reason.")
    if not (1 <= ttl_hours <= MAX_TTL_HOURS):
        errors.append(f"Invalid ttl_hours: {ttl_hours}. Must be between 1 and {MAX_TTL_HOURS}.")

    state_marker: dict[str, Any] | None = None
    inventory: list[dict[str, Any]] = []
    if require_live_state and not errors:
        # "verified" is holdable too: the staging run can fail in a step after
        # the rehearsal verification (staging deploy 44261935709 failed in the
        # remote proof), and that release must still be retained for cleanup.
        state_marker, inventory, state_errors = _load_live_state_for_release(
            release_id,
            Path(state_dir),
            require_statuses=frozenset({"creating", "created", "verification_failed", "verified", "held"}),
            remote_state_verified=remote_state_verified,
        )
        errors.extend(state_errors)
        if state_marker is not None and state_marker.get("status") == "creating" and (
            not isinstance(state_marker.get("snapshot_import"), Mapping)
            or not isinstance(state_marker.get("outputs"), Mapping)
        ):
            errors.append("In-progress create does not have a bound snapshot checkpoint to retain")

    authoritative_created_at = ""
    _, tfvars_path, _ = _terraform_state_paths(release_id, Path(state_dir))
    if tfvars_path.is_file():
        tfvars = _read_json_object(tfvars_path)
        if tfvars is None:
            errors.append("Cannot read authoritative created_at from the release tfvars sidecar.")
        else:
            authoritative_created_at = str(tfvars.get("created_at", "")).strip()

    if created_at is not None and authoritative_created_at:
        try:
            if parse_timestamp(created_at.isoformat()) != parse_timestamp(authoritative_created_at):
                errors.append("hold created_at does not match the immutable release creation timestamp")
        except ValueError:
            errors.append("hold created_at or authoritative release created_at is invalid")
    elif created_at is None and authoritative_created_at:
        try:
            created_at = parse_timestamp(authoritative_created_at)
        except ValueError:
            errors.append("authoritative release created_at is invalid")

    if require_live_state and not inventory:
        errors.append(
            "hold requires a non-empty verified release ownership inventory; "
            "a create failure or already-cleaned release cannot be claimed as retained"
        )

    created_dt = created_at or now_dt
    expires_dt = created_dt + timedelta(hours=ttl_hours)

    receipt = StagingLifecycleReceipt(
        action="hold",
        release_id=release_id,
        candidate_sha="",
        manifest_digest_prefix="",
        success=len(errors) == 0,
        timestamp=format_timestamp(now_dt),
        resources=(
            [
                {
                    "id": str(row.get("id") or row.get("name", "unknown")),
                    "type": str(row.get("type", "unknown")),
                    "release_id": release_id,
                    "status": "retained_for_debugging",
                    "created_at": str(row.get("created_at") or format_timestamp(created_dt)),
                    "expires_at": str(row.get("expires_at") or format_timestamp(expires_dt)),
                    "ttl_hours": ttl_hours,
                    "labels": dict(row.get("labels", {})),
                }
                for row in inventory
            ]
            if inventory
            else [
                {
                    "release_id": release_id,
                    "owner_task_id": owner_task_id,
                    "status": "not_retained",
                    "created_at": format_timestamp(created_dt),
                    "expires_at": format_timestamp(expires_dt),
                }
            ]
        ),
        errors=errors,
        remediation_required=bool(errors),
        remediation_notes=(
            f"Ephemeral staging retained for debugging until {format_timestamp(expires_dt)}."
            if not errors
            else "Staging retention was refused; inspect the create state before retrying."
        ),
        metadata={
            "secret_values_redacted": True,
            "ttl_policy": "debug_retention",
            "ttl_hours": ttl_hours,
            "owner_task_id": owner_task_id,
            "live_state_required": require_live_state,
            "remote_state_verified": remote_state_verified,
            "state_status": state_marker.get("status") if state_marker else None,
        },
    )

    if receipt.success and require_live_state:
        _write_lifecycle_state(
            release_id,
            Path(state_dir),
            status="held",
            identity={
                "release_id": release_id,
                "owner_task_id": owner_task_id,
                "created_at": format_timestamp(created_dt),
            },
            outputs=(state_marker or {}).get("outputs") if state_marker else None,
            snapshot_import=(state_marker or {}).get("snapshot_import"),
        )

    if receipt_path:
        out_path = Path(receipt_path).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")

    return receipt



def _release_group_key(labels: Mapping[str, str], resource_id: str) -> str:
    """Group scanned resources the way a release-scoped destroy would hit them.

    The bounded ``release_id`` label is the only identity every row shares: a
    label-only row and a row carrying ``raw_release_id`` still belong to the same
    Terraform state. A row without the label cannot be grouped at all, so it gets
    a private key and can never be cleaned as part of somebody else's release.
    """
    label_value = str(labels.get("release_id", "")).strip()
    if label_value:
        return label_value
    return f"__unlabeled__:{resource_id}"


def scan_orphans(
    *,
    project_id: str,
    resource_inventory: Sequence[Mapping[str, Any]],
    max_ttl_hours: int = DEFAULT_TTL_HOURS,
    now: datetime | None = None,
    auto_cleanup: bool = False,
    deletion_executor: Callable[[Mapping[str, Any]], bool] | None = None,
) -> OrphanScanResult:
    """Scan inventory for expired ephemeral staging resources and unmanaged orphans."""
    if not (1 <= max_ttl_hours <= MAX_TTL_HOURS):
        raise ValueError(
            f"Invalid max_ttl_hours: {max_ttl_hours}. Must be between 1 and {MAX_TTL_HOURS} hours."
        )

    now_dt = now or datetime.now(UTC)
    scanned_total = len(resource_inventory)

    active_releases: set[str] = set()
    expired_releases: set[str] = set()
    orphan_resources: list[dict[str, Any]] = []
    # Every scanned resource grouped by its bounded release label, including the
    # healthy active ones that never become orphans. Live deletion is
    # release-scoped, so the cleanup decision needs the whole release, not just
    # the rows that happened to be flagged.
    release_members: dict[str, list[dict[str, Any]]] = {}
    cleaned_resources: list[dict[str, Any]] = []
    failed_cleanups = 0
    alerts: list[str] = []
    remediation_tasks: list[dict[str, Any]] = []

    for res in resource_inventory:
        labels = res.get("labels", {})
        if not isinstance(labels, Mapping):
            # Non-mapping labels make the resource unclassifiable. Report it
            # as an orphan with malformed inventory rather than silently
            # skipping it, which would hide damaged inventory from the scanner.
            res_id = str(res.get("id") or res.get("name", "unknown"))
            res_type = str(res.get("type", "unknown"))
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "reason": (
                    "Resource has non-mapping labels; its release identity and TTL "
                    "cannot be verified. Automatic deletion is refused."
                ),
                "labels": {},
            })
            alerts.append(
                f"Malformed inventory: resource {res_type} {res_id} has non-mapping labels"
            )
            continue

        # Inventory providers do not expose a common schema. A resource with
        # any staging/ephemeral ownership signal is a candidate; missing
        # identity labels must be reported as an orphan instead of silently
        # disappearing from the scan.
        is_candidate = (
            labels.get("environment") == "staging"
            or labels.get("ephemeral") == "true"
            or bool(str(labels.get("release_id", "")).strip())
            or bool(str(labels.get("owner_task", "")).strip())
        )
        if not is_candidate:
            continue

        res_id = str(res.get("id") or res.get("name", "unknown"))
        res_type = str(res.get("type", "unknown"))

        group_key = _release_group_key(labels, res_id)
        member: dict[str, Any] = {
            "id": res_id,
            "type": res_type,
            "raw_release_id": "",
            # Default to the unsafe verdict: any row that exits this loop early
            # is unverified and must block deletion of its release.
            "expired": False,
            "deletable": False,
        }
        release_members.setdefault(group_key, []).append(member)

        if (
            labels.get("app") != "oday-plus"
            or labels.get("environment") != "staging"
            or labels.get("ephemeral") != "true"
        ):
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "reason": "Invalid or incomplete staging identity labels (app/environment/ephemeral)",
                "labels": dict(labels),
            })
            alerts.append(f"Staging candidate has incomplete identity labels: {res_type} {res_id}")
            continue

        # Check managed_by label
        if labels.get("managed_by") != "terraform":
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "reason": "Missing or invalid managed_by label on ephemeral resource",
                "labels": dict(labels),
            })
            alerts.append(f"Unmanaged orphan resource found: {res_type} {res_id}")
            continue

        release_id = str(labels.get("release_id", "")).strip()
        raw_release_id = _authoritative_inventory_release_id(res, labels)
        member["raw_release_id"] = raw_release_id
        identity_error = ""
        if not raw_release_id:
            identity_error = (
                "Missing or mismatched authoritative raw_release_id for the bounded release label; "
                "automatic deletion is refused"
            )
        created_str = labels.get("created_at", "")
        expires_str = labels.get("expires_at", "")

        # Check full ownership labels
        candidate_sha = str(labels.get("candidate_sha", "")).strip()
        manifest_prefix = str(labels.get("manifest_digest_prefix", "")).strip()
        owner_task = str(labels.get("owner_task", "")).strip()

        if not release_id or not candidate_sha or not manifest_prefix or not owner_task:
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "release_id": release_id,
                "raw_release_id": raw_release_id,
                "reason": "Incomplete ownership labels (release_id, candidate_sha, manifest_digest_prefix, owner_task)",
                "labels": dict(labels),
            })
            alerts.append(f"Orphan resource with incomplete ownership labels: {res_type} {res_id}")
            continue

        if not created_str or not expires_str:
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "release_id": release_id,
                "raw_release_id": raw_release_id,
                "reason": "Missing created_at or expires_at ownership label",
                "labels": dict(labels),
            })
            alerts.append(f"Orphan resource missing TTL labels: {res_type} {res_id}")
            continue

        # Determine expiration
        is_expired = False
        try:
            created_dt = parse_timestamp(created_str)
            expires_dt = parse_timestamp(expires_str)
        except ValueError:
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "release_id": release_id,
                "raw_release_id": raw_release_id,
                "reason": "Invalid created_at or expires_at ownership label",
                "labels": dict(labels),
            })
            alerts.append(f"Orphan resource has invalid TTL labels: {res_type} {res_id}")
            continue

        if expires_dt < created_dt:
            orphan_resources.append({
                "id": res_id,
                "type": res_type,
                "release_id": release_id,
                "raw_release_id": raw_release_id,
                "reason": "expires_at precedes created_at",
                "labels": dict(labels),
            })
            alerts.append(f"Orphan resource has inverted TTL labels: {res_type} {res_id}")
            continue

        # Determine expiration & policy compliance
        is_over_policy = (expires_dt - created_dt > timedelta(hours=max_ttl_hours))
        is_expired = (now_dt >= expires_dt)
        member["expired"] = is_expired
        member["deletable"] = bool(raw_release_id) and is_staging_ephemeral_resource(labels, raw_release_id)
        identity_prefix = f"{identity_error}; " if identity_error else ""

        if is_expired:
            expired_releases.add(release_id)
            if is_over_policy:
                orphan_resources.append({
                    "id": res_id,
                    "type": res_type,
                    "release_id": release_id,
                    "raw_release_id": raw_release_id,
                    "reason": f"{identity_prefix}Resource expired and exceeded TTL policy ({max_ttl_hours}h)",
                    "labels": dict(labels),
                })
                alerts.append(f"Expired staging resource found (exceeded TTL policy {max_ttl_hours}h): {res_type} {res_id} (release: {release_id})")
            else:
                orphan_resources.append({
                    "id": res_id,
                    "type": res_type,
                    "release_id": release_id,
                    "raw_release_id": raw_release_id,
                    "reason": f"{identity_prefix}Resource expired (exceeded TTL {max_ttl_hours}h)",
                    "labels": dict(labels),
                })
                alerts.append(f"Expired staging resource found: {res_type} {res_id} (release: {release_id})")
        else:
            active_releases.add(release_id)
            if is_over_policy:
                orphan_resources.append({
                    "id": res_id,
                    "type": res_type,
                    "release_id": release_id,
                    "raw_release_id": raw_release_id,
                    "reason": f"{identity_prefix}TTL exceeds policy maximum of {max_ttl_hours}h",
                    "labels": dict(labels),
                })
                alerts.append(f"Staging resource exceeds maximum TTL: {res_type} {res_id}")
            elif identity_error:
                orphan_resources.append({
                    "id": res_id,
                    "type": res_type,
                    "release_id": release_id,
                    "raw_release_id": raw_release_id,
                    "reason": identity_error,
                    "labels": dict(labels),
                })
                alerts.append(f"Staging resource has no authoritative raw release identity: {res_type} {res_id}")

    # Perform auto cleanup on expired resources if requested
    if auto_cleanup and orphan_resources:
        # A live deletion executor is release-scoped: destroying one expired
        # resource tears down the whole release graph (and its Terraform state).
        # Deleting per item would therefore take active siblings with it, so a
        # release is only cleanable when every scanned member of it is verified
        # expired and carries a complete, resolvable ownership identity.
        release_gate: dict[str, str] = {}
        for gate_key, members in release_members.items():
            raw_ids = {m["raw_release_id"] for m in members if m["raw_release_id"]}
            if any(not m["expired"] for m in members):
                release_gate[gate_key] = (
                    "Release still has active or unverified resources; release-scoped automatic "
                    "deletion is refused because it would destroy resources that are not expired."
                )
            elif any(not m["deletable"] for m in members):
                release_gate[gate_key] = (
                    "Release has resources without a complete authoritative ownership identity; "
                    "release-scoped automatic deletion is refused."
                )
            elif len(raw_ids) != 1:
                release_gate[gate_key] = (
                    "Release label resolves to more than one raw release identity; "
                    "release-scoped automatic deletion is refused."
                )

        for item in orphan_resources:
            res_dict = {
                "id": item["id"],
                "type": item["type"],
                "labels": item.get("labels", {}),
                "release_id": item.get("raw_release_id") or "",
                "raw_release_id": item.get("raw_release_id") or "",
            }
            rel_id = str(item.get("raw_release_id") or "")

            # Only a complete, exact ownership set may be handed to cleanup.
            # Incomplete or unmanaged candidates are remediation-only; treating
            # their zero-match result as success would hide an orphan forever.
            if not rel_id or not is_staging_ephemeral_resource(res_dict["labels"], rel_id):
                failed_cleanups += 1
                remediation_tasks.append({
                    "task_type": "ephemeral_staging_orphan_remediation",
                    "resource_id": item["id"],
                    "resource_type": item["type"],
                    "release_id": rel_id,
                    "errors": ["Resource lacks complete authoritative ownership labels; automatic deletion refused."],
                    "timestamp": format_timestamp(now_dt),
                })
                continue

            # Active resources (expires_at > now) must NEVER be auto-deleted.
            # They are remediation-only until expired.
            item_labels = res_dict["labels"]
            expires_str = str(item_labels.get("expires_at", "")).strip()
            try:
                item_expires_dt = parse_timestamp(expires_str)
                if now_dt < item_expires_dt:
                    failed_cleanups += 1
                    remediation_tasks.append({
                        "task_type": "ephemeral_staging_orphan_remediation",
                        "resource_id": item["id"],
                        "resource_type": item["type"],
                        "release_id": rel_id,
                        "errors": ["Resource is active (expires_at > now); automatic deletion refused for over-policy staging resource."],
                        "timestamp": format_timestamp(now_dt),
                    })
                    continue
            except Exception:
                failed_cleanups += 1
                remediation_tasks.append({
                    "task_type": "ephemeral_staging_orphan_remediation",
                    "resource_id": item["id"],
                    "resource_type": item["type"],
                    "release_id": rel_id,
                    "errors": ["Invalid expires_at timestamp; automatic deletion refused."],
                    "timestamp": format_timestamp(now_dt),
                })
                continue

            # Even a fully cleanable resource is refused while any sibling in the
            # same release is still active or unverified.
            gate_reason = release_gate.get(_release_group_key(item_labels, str(item["id"])))
            if gate_reason:
                failed_cleanups += 1
                remediation_tasks.append({
                    "task_type": "ephemeral_staging_orphan_remediation",
                    "resource_id": item["id"],
                    "resource_type": item["type"],
                    "release_id": rel_id,
                    "errors": [gate_reason],
                    "timestamp": format_timestamp(now_dt),
                })
                continue

            cleanup_res = cleanup_ephemeral_staging(
                release_id=rel_id if rel_id else "unknown",
                project_id=project_id,
                resource_inventory=[res_dict],
                dry_run=False,
                now=now_dt,
                deletion_executor=deletion_executor,
                allow_empty=False,
            )
            if cleanup_res.success:
                cleaned_resources.extend(cleanup_res.resources)
            else:
                failed_cleanups += 1
                remediation_tasks.append({
                    "task_type": "ephemeral_staging_cleanup_remediation",
                    "resource_id": item["id"],
                    "resource_type": item["type"],
                    "release_id": rel_id,
                    "errors": cleanup_res.errors,
                    "timestamp": format_timestamp(now_dt),
                })

    return OrphanScanResult(
        scanned_at=format_timestamp(now_dt),
        project_id=project_id,
        total_scanned=scanned_total,
        active_count=len(active_releases),
        expired_count=len(expired_releases),
        orphan_count=len(orphan_resources),
        cleaned_count=len(cleaned_resources),
        failed_cleanups=failed_cleanups,
        expired_releases=sorted(expired_releases),
        orphan_resources=orphan_resources,
        cleaned_resources=cleaned_resources,
        alerts=alerts,
        remediation_tasks=remediation_tasks,
    )


def extend_staging_ttl(
    release_id: str,
    extend_hours: int,
    reason: str,
    owner: str,
    current_expires_at: datetime,
    max_total_ttl_hours: int = MAX_TTL_HOURS,
    now: datetime | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Extend TTL for debugging a failed staging deployment with mandatory owner and reason.

    Policy:
    - Ephemeral staging retention on failure must NOT exceed 24 hours without explicit owner and reason.
    - Maximum allowable extension cannot exceed 168 hours (7 days) from initial creation.
    - Authoritative created_at timestamp is REQUIRED to prevent exceeding max TTL across multiple extensions.
    """
    now_dt = now or datetime.now(UTC)

    if not reason or not reason.strip():
        raise ValueError("TTL extension requires a non-empty documented 'reason'.")

    if not owner or not owner.strip():
        raise ValueError("TTL extension requires a non-empty 'owner' identifier.")

    if extend_hours <= 0:
        raise ValueError("extend_hours must be positive.")

    # This argument is retained for callers that set a scanner-specific
    # policy, but it cannot weaken the product-wide retention contract.  A
    # caller-provided 999h cap used to make an otherwise valid release exceed
    # the hard 168h maximum.
    if not isinstance(max_total_ttl_hours, int) or isinstance(max_total_ttl_hours, bool):
        raise ValueError("max_total_ttl_hours must be an integer between 1 and 168 hours.")
    if not 1 <= max_total_ttl_hours <= MAX_TTL_HOURS:
        raise ValueError(
            f"max_total_ttl_hours must be between 1 and {MAX_TTL_HOURS} hours."
        )

    if created_at is None:
        raise ValueError("TTL extension requires an authoritative 'created_at' timestamp.")

    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    else:
        created_at = created_at.astimezone(UTC)

    if current_expires_at.tzinfo is None:
        current_expires_at = current_expires_at.replace(tzinfo=UTC)
    else:
        current_expires_at = current_expires_at.astimezone(UTC)

    if created_at > current_expires_at:
        raise ValueError("created_at cannot be after current_expires_at.")

    if created_at > now_dt + timedelta(minutes=5):
        raise ValueError("created_at cannot be in the future.")

    new_expires_at = current_expires_at + timedelta(hours=extend_hours)
    total_ttl_hours = (new_expires_at - created_at).total_seconds() / 3600.0

    if total_ttl_hours <= 0:
        raise ValueError("Total TTL after extension must be positive.")

    if total_ttl_hours > max_total_ttl_hours:
        raise ValueError(
            f"Total TTL after extension ({total_ttl_hours:.1f}h) exceeds maximum allowable TTL of {max_total_ttl_hours} hours."
        )

    return {
        "release_id": release_id,
        "extended_by_hours": extend_hours,
        "owner": owner.strip(),
        "reason": reason.strip(),
        "previous_expires_at": format_timestamp(current_expires_at),
        "new_expires_at": format_timestamp(new_expires_at),
        "extended_at": format_timestamp(now_dt),
        "total_ttl_hours": total_ttl_hours,
    }


VARIABLE_BLOCK_START_PATTERN = re.compile(r'^variable\s+"([A-Za-z0-9_-]+)"\s*\{', re.MULTILINE)
HCL_STRING_BODY = r'((?:[^"\\]|\\.)*)'
CAN_REGEX_PATTERN = re.compile(r'can\(\s*regex\(\s*"' + HCL_STRING_BODY + r'"\s*,\s*var\.([A-Za-z0-9_-]+)\s*\)\s*\)')


def _hcl_block_body(text: str, open_brace_index: int) -> str:
    """Return the body of the HCL block whose opening brace is at the given index.

    Quoted strings and ``#`` / ``//`` line comments are skipped so a brace or an
    unbalanced quote inside them cannot confuse the depth count.
    """
    depth = 0
    in_string = False
    escaped = False
    index = open_brace_index
    while index < len(text):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
        elif char == "#" or (char == "/" and text[index + 1 : index + 2] == "/"):
            newline = text.find("\n", index)
            if newline == -1:
                break
            index = newline
            continue
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_index + 1 : index]
        index += 1
    return ""


def parse_module_variables(variables_text: str) -> dict[str, dict[str, Any]]:
    """Parse ``variable`` blocks into a declaration map for cross-layer checks.

    Only the parts the tfvars contract depends on are extracted: whether the
    variable has a default, and what its ``validation`` blocks accept.
    """
    declarations: dict[str, dict[str, Any]] = {}
    for match in VARIABLE_BLOCK_START_PATTERN.finditer(variables_text):
        name = match.group(1)
        body = _hcl_block_body(variables_text, match.end() - 1)
        conditions = re.findall(r"^\s*condition\s*=\s*(.+)$", body, re.MULTILINE)
        patterns: list[str] = []
        for condition in conditions:
            for raw_pattern, target in CAN_REGEX_PATTERN.findall(condition):
                if target != name:
                    continue
                try:
                    patterns.append(json.loads(f'"{raw_pattern}"'))
                except json.JSONDecodeError:
                    patterns.append(raw_pattern)
        joined = " ".join(conditions)
        declarations[name] = {
            "has_default": bool(re.search(r"^\s*default\s*=", body, re.MULTILINE)),
            "patterns": patterns,
            "allows_null": f"var.{name} == null" in joined,
            "allows_empty": f'var.{name} == ""' in joined,
        }
    return declarations


def validate_tfvars_against_module(
    tfvars: Mapping[str, Any], module_dir: Path
) -> list[str]:
    """Check that generated tfvars are actually accepted by the module's variables.

    Terraform rejects a whole plan/apply when any ``-var-file`` value fails a
    ``validation`` block, so a producer/module mismatch fails closed at deploy
    time rather than in any Python test.  This check runs the module's own
    declared rules against the exact mapping :func:`generate_tfvars` emits.
    """
    variables_path = module_dir / "variables.tf"
    if not variables_path.is_file():
        return [f"Missing required module file: variables.tf (in {module_dir})"]

    declarations = parse_module_variables(variables_path.read_text(encoding="utf-8"))
    errors: list[str] = []

    for name in sorted(set(tfvars) - set(declarations)):
        errors.append(f"tfvars key {name!r} is not a declared module variable.")

    for name, declaration in sorted(declarations.items()):
        if name not in tfvars:
            if not declaration["has_default"]:
                errors.append(
                    f"tfvars is missing required module variable {name!r} (no default declared)."
                )
            continue

        value = tfvars[name]
        if value is None:
            if not declaration["allows_null"]:
                errors.append(f"tfvars sets {name!r} to null, which the module rejects.")
            continue
        if not isinstance(value, str):
            continue
        if value == "":
            if declaration["patterns"] and not declaration["allows_empty"]:
                errors.append(
                    f"tfvars sets {name!r} to an empty string, which the module rejects; "
                    "omit the key or emit a valid value."
                )
            continue
        for pattern in declaration["patterns"]:
            if not re.search(pattern, value):
                errors.append(
                    f"tfvars value for {name!r} ({value!r}) fails the module validation "
                    f"pattern {pattern!r}."
                )

    return errors


def _contract_probe_config() -> StagingConfig:
    """Canonical no-explicit-tenant config used to exercise the tfvars contract.

    This mirrors the default CLI create path (``--tenant-id`` omitted), which is
    the combination that must never produce tfvars the module refuses.
    """
    return StagingConfig(
        release_id="odp-contract-probe-001",
        candidate_sha="0" * 40,
        manifest_digest="sha256:" + "0" * 64,
        project_id="oday-staging-probe",
        owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        kms_key_id="projects/oday-staging-probe/locations/asia-east1/keyRings/staging/cryptoKeys/release",
        deployer_service_account_email="deployer@oday-staging-probe.iam.gserviceaccount.com",
        created_at="2026-01-01T00:00:00Z",
    )


def validate_module_contract(module_dir: Path) -> list[str]:
    """Validate that the Terraform ephemeral_staging module meets all architectural rules."""
    errors: list[str] = []
    required_files = ("main.tf", "variables.tf", "outputs.tf")

    for fn in required_files:
        p = module_dir / fn
        if not p.is_file():
            errors.append(f"Missing required module file: {fn}")

    if errors:
        return errors

    main_text = (module_dir / "main.tf").read_text(encoding="utf-8")
    vars_text = (module_dir / "variables.tf").read_text(encoding="utf-8")
    out_text = (module_dir / "outputs.tf").read_text(encoding="utf-8")

    # Required resources in main.tf
    expected_resources = (
        'resource "google_sql_database" "staging"',
        'resource "google_sql_user" "staging"',
        'resource "google_secret_manager_secret" "staging_database_url"',
        'resource "google_storage_bucket" "staging_data"',
        'resource "google_service_account" "staging_runtime"',
        'resource "google_service_account" "staging_web"',
        'resource "google_service_account" "staging_worker"',
        'resource "google_cloud_run_v2_service" "staging_api"',
        'resource "google_cloud_run_v2_service" "staging_web"',
        'resource "google_cloud_run_v2_job" "staging_migration"',
        'resource "google_cloud_run_v2_job" "staging_worker"',
        'resource "google_cloud_run_v2_job" "staging_scheduler"',
        'resource "google_cloud_run_v2_job" "staging_admin_bootstrap"',
        'resource "google_cloud_run_v2_service_iam_member" "staging_worker_invokes_api"',
        'resource "google_pubsub_topic" "staging_jobs"',
        'resource "google_pubsub_subscription" "staging_jobs"',
        'resource "google_cloud_scheduler_job" "staging_worker_trigger"',
    )
    for res in expected_resources:
        if res not in main_text:
            errors.append(f"main.tf is missing expected resource: {res}")

    # Paused scheduler check
    if not re.search(r"paused\s*=\s*true", main_text):
        errors.append("google_cloud_scheduler_job.staging_worker_trigger must start paused (`paused = true`).")
    if 'ODP_EXTERNAL_PROVIDER_MODE"\n        value = "fixture"' in main_text:
        errors.append("staging API must keep external provider mode disabled, not fixture-backed.")
    all_traffic_count = main_text.count('egress = "ALL_TRAFFIC"')
    if all_traffic_count != 6:
        errors.append(
            "all six release-scoped Cloud Run resources must use ALL_TRAFFIC through the controlled VPC; "
            f"found {all_traffic_count}."
        )
    if 'egress = "PRIVATE_RANGES_ONLY"' in main_text:
        errors.append(
            "release-scoped Cloud Run resources must not use PRIVATE_RANGES_ONLY; "
            "the live public egress deny probe requires ALL_TRAFFIC."
        )

    # Required labels check
    required_labels = (
        "release_id",
        "tenant",
        "candidate_sha",
        "manifest_digest_prefix",
        "created_at",
        "expires_at",
        "owner_task",
        "ephemeral",
        "environment",
        "app",
    )
    for label in required_labels:
        if label not in main_text:
            errors.append(f"resource_labels is missing required tracking label: {label}")

    # created_at and tenant_id variables check
    if 'variable "created_at"' not in vars_text:
        errors.append("variables.tf is missing required variable `created_at` for idempotent applies.")
    if 'variable "tenant_id"' not in vars_text:
        errors.append("variables.tf is missing required variable `tenant_id` for release-scoped tenant isolation.")

    # outputs check
    if 'output "staging_tenant_id"' not in out_text:
        errors.append("outputs.tf is missing required output `staging_tenant_id`.")
    for output_name in REQUIRED_STAGING_OUTPUTS:
        if f'output "{output_name}"' not in out_text:
            errors.append(f"outputs.tf is missing required release-scoped output `{output_name}`.")

    # No forbidden secret exposure in outputs
    forbidden_in_outputs = (
        "random_password.staging_db.result",
        "random_password.staging_cursor_signing_key.result",
        "random_password.staging_web_session.result",
        "random_password.staging_identity_token_signing_key.result",
        "random_password.staging_admin_initial.result",
        "random_password.staging_admin_sign_in.result",
        "secret_data",
        "password",
    )
    for forbidden in forbidden_in_outputs:
        if forbidden in out_text:
            errors.append(f"outputs.tf must not expose sensitive secret token: {forbidden!r}")

    # Cross-layer contract: the tfvars this repo generates for the default
    # create path must satisfy the module's own variable validations.
    probe_config = _contract_probe_config()
    try:
        probe_tfvars = generate_tfvars(probe_config)
    except ValueError as exc:  # pragma: no cover - probe config is static
        errors.append(f"tfvars contract probe could not be generated: {exc}")
    else:
        errors.extend(validate_tfvars_against_module(probe_tfvars, module_dir))

        # The module tolerates a null/empty tenant by deriving one, but the
        # generated tfvars are also the durable record used by the immutable
        # release identity check, so they must pin the tenant explicitly.
        expected_tenant = derive_release_tenant_id(probe_config.release_id)
        probe_tenant = str(probe_tfvars.get("tenant_id", "")).strip()
        if probe_tenant != expected_tenant:
            errors.append(
                "generated tfvars must record the deterministic release-derived tenant_id "
                f"{expected_tenant!r} when no tenant is supplied, got {probe_tenant!r}."
            )

    return errors


# --- CLI Interface ---


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="ODay Plus Ephemeral Staging Lifecycle Manager"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_terraform_options(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--terraform-module-dir",
            default=str(DEFAULT_EPHEMERAL_MODULE_DIR),
            help="Ephemeral staging Terraform module directory",
        )
        subparser.add_argument(
            "--state-dir",
            default=str(DEFAULT_EPHEMERAL_STATE_DIR),
            help="Directory for per-release Terraform state and tfvars",
        )
        subparser.add_argument(
            "--terraform-bin",
            default="terraform",
            help="Terraform executable",
        )
        subparser.add_argument(
            "--skip-terraform-init",
            action="store_true",
            help="Skip Terraform init when the module is already initialized",
        )
        subparser.add_argument(
            "--terraform-backend-bucket",
            default="",
            help="Protected GCS bucket for the durable Terraform backend",
        )
        subparser.add_argument(
            "--terraform-backend-prefix",
            default="",
            help="Release-scoped prefix for the durable Terraform backend",
        )

    # create
    create_p = subparsers.add_parser("create", help="Plan or create ephemeral staging")
    create_p.add_argument("--release-id", required=True, help="Release identifier")
    create_p.add_argument("--tenant-id", default="", help="Tenant identifier for staging tenant isolation")
    create_p.add_argument("--candidate-sha", required=True, help="Exact 40-character commit SHA")
    create_p.add_argument("--manifest-digest", required=True, help="SHA256 manifest digest")
    create_p.add_argument("--project-id", required=True, help="GCP Project ID")
    create_p.add_argument("--region", default="asia-east1", help="GCP Region")
    create_p.add_argument("--cloud-sql-instance", default="oday-staging-db", help="Cloud SQL instance")
    create_p.add_argument("--api-image", required=True, help="API image reference with @sha256")
    create_p.add_argument("--web-image", required=True, help="Web image reference with @sha256")
    create_p.add_argument("--worker-image", required=True, help="Worker image reference with @sha256")
    create_p.add_argument("--scheduler-image", required=True, help="Scheduler image reference with @sha256")
    create_p.add_argument("--ttl-hours", type=int, default=DEFAULT_TTL_HOURS, help="TTL in hours")
    create_p.add_argument("--created-at", default="", help="Creation timestamp ISO")
    create_p.add_argument("--owner-task-id", required=True, help="Owner Task ID")
    create_p.add_argument(
        "--release-profile",
        required=True,
        choices=STAGING_RELEASE_PROFILES,
        help="Release profile of the admitted manifest (written to the runtime env)",
    )
    create_p.add_argument("--dry-run", action="store_true", help="Perform dry-run planning only")
    create_p.add_argument("--manifest", type=Path, help="Admitted Build manifest, required for live Full create")
    create_p.add_argument("--recovery-bundle-uri", default="", help="Protected Staging recovery bundle URI")
    create_p.add_argument("--run-attempt", default="", help="GitHub run id and attempt of the admitted deploy")
    create_p.add_argument("--tfvars-out", help="Path to write tfvars JSON")
    create_p.add_argument("--cloud-sql-connection-name", default="", help="Cloud SQL connection name")
    create_p.add_argument(
        "--cloud-sql-service-account-email",
        default="",
        help="Service account of the Cloud SQL instance (backup/restore drill bucket access)",
    )
    create_p.add_argument(
        "--restore-ab-alembic-revision",
        default="",
        help=(
            "When set, read back the two derived W3 A/B restore rehearsal instances before "
            "create and grant their Cloud SQL service accounts access to the release bucket"
        ),
    )
    create_p.add_argument("--network-name", default="oday-staging-vpc", help="Staging VPC network")
    create_p.add_argument("--subnetwork-name", default="oday-staging-subnet", help="Staging VPC subnetwork")
    create_p.add_argument("--kms-key-id", default="", help="CMEK key id")
    create_p.add_argument("--deployer-service-account-email", default="", help="Terraform deployer identity")
    create_p.add_argument("--receipt", help="Path to write create receipt JSON")
    create_p.add_argument(
        "--outputs-out",
        help="Path to write the validated, secret-free Terraform output handoff",
    )
    add_terraform_options(create_p)

    # verify
    verify_p = subparsers.add_parser("verify", help="Run 11-stage rehearsal verification on ephemeral staging")
    verify_p.add_argument("--release-id", required=True, help="Release identifier")
    verify_p.add_argument("--candidate-sha", required=True, help="Exact 40-character commit SHA")
    verify_p.add_argument("--manifest-digest", required=True, help="SHA256 manifest digest")
    verify_p.add_argument("--manifest", type=Path, help="Admitted Build manifest, required for live verification")
    verify_p.add_argument("--project-id", required=True, help="GCP Project ID")
    verify_p.add_argument("--region", default="asia-east1", help="GCP Region")
    verify_p.add_argument("--cloud-sql-instance", default="", help="Long-lived staging Cloud SQL foundation instance")
    verify_p.add_argument("--worker-image", default="", help="Worker image reference with @sha256")
    verify_p.add_argument("--scheduler-image", default="", help="Scheduler image reference with @sha256")
    verify_p.add_argument("--dry-run", action="store_true", help="Perform dry-run verification")
    verify_p.add_argument("--operator-identity", default="", help="Optional operator identity to assert least privilege")
    verify_p.add_argument(
        "--release-profile",
        required=True,
        choices=STAGING_RELEASE_PROFILES,
        help="Release profile of the admitted manifest; the runtime must report it",
    )
    verify_p.add_argument(
        "--outputs-file",
        help="Validated, secret-free Terraform output handoff from create",
    )
    verify_p.add_argument("--receipt", help="Path to write verification receipt JSON")
    verify_p.add_argument(
        "--restore-ab-alembic-revision",
        default="",
        help=(
            "Also prove an isolated A->B backup restore in backup_restore_drill; the operator-created "
            "instances must be exactly the release's derived A/B names. The value is the Alembic "
            "revision the synthetic fixture records and B must read back."
        ),
    )
    add_terraform_options(verify_p)

    restore_clean_p = subparsers.add_parser(
        "cleanup-restore-ab",
        help="Retire exactly the A/B restore rehearsal instances and A's backup from a verify receipt",
    )
    restore_clean_p.add_argument("--release-id", required=True, help="Release identifier")
    restore_clean_p.add_argument("--project-id", required=True, help="GCP Project ID")
    restore_clean_p.add_argument("--verify-receipt", required=True, help="Verify receipt carrying the A/B cleanup list")
    restore_clean_p.add_argument("--dry-run", action="store_true", help="Validate the plan without deleting")
    restore_clean_p.add_argument("--receipt", help="Path to write the cleanup receipt JSON")

    # hold
    hold_p = subparsers.add_parser("hold", help="Hold ephemeral staging resources for debugging upon failure")
    hold_p.add_argument("--release-id", required=True, help="Release identifier")
    hold_p.add_argument("--project-id", required=True, help="GCP Project ID")
    hold_p.add_argument("--owner-task-id", required=True, help="Owner Task ID")
    hold_p.add_argument("--reason", required=True, help="Documented reason for retention")
    hold_p.add_argument("--ttl-hours", type=int, default=DEFAULT_TTL_HOURS, help="TTL in hours")
    hold_p.add_argument("--created-at", default="", help="Creation timestamp ISO")
    hold_p.add_argument("--receipt", help="Path to write hold receipt JSON")
    add_terraform_options(hold_p)

    # cleanup
    clean_p = subparsers.add_parser("cleanup", help="Clean up ephemeral staging resources")
    clean_p.add_argument("--release-id", required=True, help="Target release identifier")
    clean_p.add_argument("--project-id", required=True, help="GCP Project ID")
    clean_p.add_argument("--dry-run", action="store_true", help="Perform dry-run without deletion")
    clean_p.add_argument("--inventory-file", help="JSON file with resource inventory for label filtering")
    clean_p.add_argument("--allow-empty", action="store_true", help="Allow empty inventory without error")
    clean_p.add_argument("--receipt", help="Path to write cleanup receipt JSON")
    add_terraform_options(clean_p)

    # scan-orphans
    scan_p = subparsers.add_parser("scan-orphans", help="Scan for expired ephemeral staging resources")
    scan_p.add_argument("--project-id", required=True, help="GCP Project ID")
    scan_p.add_argument("--max-ttl-hours", type=int, default=DEFAULT_TTL_HOURS, help="Max TTL threshold")
    scan_p.add_argument("--inventory-file", required=True, help="JSON file containing resource inventory")
    scan_p.add_argument("--auto-cleanup", action="store_true", help="Automatically delete expired resources")
    add_terraform_options(scan_p)

    # extend-ttl
    ext_p = subparsers.add_parser("extend-ttl", help="Extend TTL for debugging failed staging run")
    ext_p.add_argument("--release-id", required=True, help="Release identifier")
    ext_p.add_argument("--extend-hours", type=int, required=True, help="Hours to extend")
    ext_p.add_argument("--owner", required=True, help="Owner identity requesting extension")
    ext_p.add_argument("--reason", required=True, help="Documented reason for extension")
    ext_p.add_argument("--current-expires-at", required=True, help="Current expires_at ISO timestamp")
    ext_p.add_argument("--created-at", required=True, help="Initial created_at ISO timestamp")

    recovery = subparsers.add_parser("persist-recovery", help="Persist and verify the protected staging recovery bundle")
    recovery.add_argument("--release-id", required=True)
    recovery.add_argument("--state-dir", type=Path, required=True)
    recovery.add_argument("--bundle-uri", required=True)
    recovery.add_argument("--receipt", type=Path, required=True)
    recovery.add_argument("--candidate-sha", required=True)
    recovery.add_argument("--manifest-digest", required=True)
    recovery.add_argument("--run-attempt", required=True)
    phase = recovery.add_mutually_exclusive_group(required=True)
    phase.add_argument("--outputs-file", type=Path)
    phase.add_argument("--create-receipt", type=Path)

    export = subparsers.add_parser(
        "export-snapshot", help="Create native SQL from the prepared, already-masked Full Staging database",
    )
    export.add_argument("--release-id", required=True)
    export.add_argument("--output", required=True, type=Path)

    # validate-contract
    val_p = subparsers.add_parser("validate-contract", help="Validate ephemeral staging Terraform module")
    val_p.add_argument("--module-dir", default="infra/terraform/modules/ephemeral_staging", help="Module dir")

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    if args.command == "export-snapshot":
        from psycopg import Error as PostgreSQLError

        from product_ops.deployment.release_manifest import compute_data_contract_digest
        from product_ops.deployment.staging_snapshot import (
            StagingSnapshotValidationError,
            export_prepared_staging_snapshot,
        )

        try:
            if not RELEASE_ID_PATTERN.fullmatch(args.release_id):
                raise StagingSnapshotValidationError("The prepared snapshot requires a valid release ID")
            database_url = os.environ.get("ODAY_DATABASE_URL", "")
            if not database_url:
                raise StagingSnapshotValidationError("ODAY_DATABASE_URL must identify the prepared database")
            tenant_id = derive_release_tenant_id(args.release_id)
            data_contract_digest = compute_data_contract_digest()
            content_sha256, counts = export_prepared_staging_snapshot(
                database_url, tenant_id=tenant_id, destination=args.output,
            )
        except StagingSnapshotValidationError as exc:
            print(f"Snapshot export failed. {exc}", file=sys.stderr)
            return 1
        except (OSError, RuntimeError, ValueError, PostgreSQLError) as exc:
            print(f"Snapshot export failed ({type(exc).__name__}).", file=sys.stderr)
            return 1
        print(json.dumps({
            "release_id": args.release_id,
            "tenant_id": tenant_id,
            "content_sha256": content_sha256,
            "data_contract_digest": data_contract_digest,
            "copy_counts": counts,
        }, sort_keys=True))
        return 0

    if args.command == "persist-recovery":
        try:
            persist_staging_recovery(
                release_id=args.release_id,
                state_dir=args.state_dir,
                bundle_uri=args.bundle_uri,
                receipt_path=args.receipt,
                candidate_sha=args.candidate_sha,
                manifest_digest=args.manifest_digest,
                run_attempt=args.run_attempt,
                outputs_path=args.outputs_file,
                create_receipt_path=args.create_receipt,
            )
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            print(f"Staging recovery persistence failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.command == "create":
        admitted_manifest, manifest_errors = _load_admitted_staging_manifest(
            args.manifest, release_id=args.release_id, candidate_sha=args.candidate_sha,
            manifest_digest=args.manifest_digest, release_profile=args.release_profile,
            dry_run=args.dry_run, action="creation",
        )
        if manifest_errors:
            for error in manifest_errors:
                print(f"ERROR: {error}", file=sys.stderr)
            return 1
        audit_worm = None
        if not args.dry_run:
            try:
                audit_worm = staging_audit_worm_inputs(
                    args.release_profile, args.project_id, os.environ.get("ODP_AUDIT_WORM_SINK_URI", ""),
                    os.environ.get(STAGING_AUDIT_RECOVERY_ROLE_ENV, ""),
                )
            except ValueError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
        try:
            sql_instance, sql_connection = resolve_cloud_sql_binding(
                args.cloud_sql_instance,
                project_id=args.project_id,
                region=args.region,
                connection_name=args.cloud_sql_connection_name,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        state_dir_path = Path(args.state_dir).expanduser().resolve()
        if not args.dry_run and not args.outputs_out:
            print(
                "ERROR: live staging create requires --outputs-out for the Terraform authority handoff",
                file=sys.stderr,
            )
            return 1
        if not args.dry_run and not (args.terraform_backend_bucket and args.terraform_backend_prefix):
            print(
                "ERROR: live staging create requires the protected GCS Terraform backend bucket and release prefix",
                file=sys.stderr,
            )
            return 1
        if audit_worm is not None:
            try:
                verify_staging_audit_foundation(
                    audit_worm, project_id=args.project_id, region=args.region, kms_key_id=args.kms_key_id or "",
                )
            except RuntimeError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1

        existing_created_at = ""
        if not args.created_at:
            _, existing_tfvars_path, existing_inventory_path = _terraform_state_paths(args.release_id, state_dir_path)
            if existing_tfvars_path.is_file():
                try:
                    data = json.loads(existing_tfvars_path.read_text(encoding="utf-8"))
                    existing_created_at = str(data.get("created_at", "")).strip()
                except Exception:
                    pass
            if not existing_created_at and existing_inventory_path.is_file():
                try:
                    inv = json.loads(existing_inventory_path.read_text(encoding="utf-8"))
                    if isinstance(inv, list) and inv and isinstance(inv[0], dict):
                        existing_created_at = str(inv[0].get("created_at", "")).strip()
                except Exception:
                    pass

        restore_ab_service_accounts: tuple[str, ...] = ()
        if args.restore_ab_alembic_revision:
            if not ALEMBIC_REVISION_PATTERN.fullmatch(args.restore_ab_alembic_revision):
                print(
                    f"ERROR: invalid restore_ab_alembic_revision {args.restore_ab_alembic_revision!r}",
                    file=sys.stderr,
                )
                return 1
            if not args.dry_run:
                try:
                    restore_ab_service_accounts = resolve_restore_ab_service_accounts(
                        args.release_id,
                        project_id=args.project_id,
                        region=args.region,
                    )
                except RuntimeError as exc:
                    print(f"ERROR: {exc}", file=sys.stderr)
                    return 1

        created_at_to_use = args.created_at or existing_created_at or format_timestamp(datetime.now(UTC))

        config = StagingConfig(
            release_id=args.release_id,
            tenant_id=args.tenant_id,
            candidate_sha=args.candidate_sha,
            manifest_digest=args.manifest_digest,
            project_id=args.project_id,
            region=args.region,
            cloud_sql_instance_name=sql_instance,
            cloud_sql_connection_name=sql_connection,
            cloud_sql_service_account_email=args.cloud_sql_service_account_email,
            restore_rehearsal_ab_service_account_emails=restore_ab_service_accounts,
            network_name=args.network_name,
            subnetwork_name=args.subnetwork_name,
            kms_key_id=args.kms_key_id or StagingConfig.__dataclass_fields__["kms_key_id"].default,
            deployer_service_account_email=(
                args.deployer_service_account_email
                or StagingConfig.__dataclass_fields__["deployer_service_account_email"].default
            ),
            api_image=args.api_image,
            web_image=args.web_image,
            worker_image=args.worker_image,
            scheduler_image=args.scheduler_image,
            release_profile=args.release_profile,
            audit_worm=audit_worm,
            ttl_hours=args.ttl_hours,
            created_at=created_at_to_use,
            owner_task_id=args.owner_task_id,
        )

        if args.dry_run:
            identity_errors = validate_immutable_release_identity(config, state_dir_path)
            if identity_errors:
                receipt = StagingLifecycleReceipt(
                    action="create",
                    release_id=config.release_id,
                    candidate_sha=config.candidate_sha,
                    manifest_digest_prefix=config.manifest_digest.replace("sha256:", "")[:16],
                    success=False,
                    timestamp=format_timestamp(datetime.now(UTC)),
                    resources=[],
                    errors=[f"Existing release state conflict for {config.release_id!r}: {'; '.join(identity_errors)}"],
                    remediation_required=False,
                    remediation_notes="Dry-run creation rejected due to immutable release identity conflict with existing release state.",
                    metadata={"dry_run": True},
                )
                if getattr(args, "receipt", None):
                    out_path = Path(args.receipt).expanduser().resolve()
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")
                print(json.dumps(receipt.to_dict(), indent=2))
                return 1

        creation_executor = None
        cleanup_executor = None
        if not args.dry_run:
            creation_executor = make_terraform_creation_executor(
                module_dir=Path(args.terraform_module_dir),
                state_dir=Path(args.state_dir),
                terraform_bin=args.terraform_bin,
                initialize=not args.skip_terraform_init,
                outputs_path=Path(args.outputs_out) if args.outputs_out else None,
                backend_bucket=args.terraform_backend_bucket,
                backend_prefix=args.terraform_backend_prefix,
                admitted_snapshot=(admitted_manifest or {}).get("data_snapshot"),
                recovery_bundle_uri=args.recovery_bundle_uri,
                run_attempt=args.run_attempt,
            )
            cleanup_executor = make_terraform_deletion_executor(
                args.release_id,
                module_dir=Path(args.terraform_module_dir),
                state_dir=Path(args.state_dir),
                terraform_bin=args.terraform_bin,
                initialize=not args.skip_terraform_init,
                backend_bucket=args.terraform_backend_bucket,
                backend_prefix=args.terraform_backend_prefix,
            )
        receipt = create_ephemeral_staging(
            config,
            dry_run=args.dry_run,
            creation_executor=creation_executor,
            cleanup_executor=cleanup_executor,
        )
        if args.tfvars_out and receipt.success:
            tfvars = generate_tfvars(config)
            Path(args.tfvars_out).write_text(json.dumps(tfvars, indent=2), encoding="utf-8")

        if getattr(args, "receipt", None):
            out_path = Path(args.receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")

        print(json.dumps(receipt.to_dict(), indent=2))
        return 0 if receipt.success else 1

    elif args.command == "verify":
        if not args.dry_run:
            _, manifest_errors = _load_admitted_staging_manifest(
                args.manifest, release_id=args.release_id, candidate_sha=args.candidate_sha,
                manifest_digest=args.manifest_digest, release_profile=args.release_profile,
                dry_run=False, action="verification",
            )
            if manifest_errors:
                for error in manifest_errors:
                    print(f"ERROR: {error}", file=sys.stderr)
                return 1
        lifecycle_outputs: Mapping[str, Any] | None = None
        if args.outputs_file:
            output_path = Path(args.outputs_file).expanduser().resolve()
            lifecycle_outputs = _read_json_object(output_path)
            if lifecycle_outputs is None:
                print(
                    f"ERROR: Terraform staging output handoff is missing or unreadable: {output_path}",
                    file=sys.stderr,
                )
                return 1
        stage_executor = None
        remote_state_verified = False
        if not args.dry_run and (args.terraform_backend_bucket or args.terraform_backend_prefix):
            try:
                backend_args = _terraform_backend_arguments(
                    backend_bucket=args.terraform_backend_bucket,
                    backend_prefix=args.terraform_backend_prefix,
                )
                _run_terraform(
                    module_dir=Path(args.terraform_module_dir).expanduser().resolve(),
                    terraform_bin=args.terraform_bin,
                    arguments=["init", "-input=false", "-upgrade=false", *backend_args],
                )
                _terraform_state_pull(
                    module_dir=Path(args.terraform_module_dir).expanduser().resolve(),
                    terraform_bin=args.terraform_bin,
                )
                if lifecycle_outputs is None:
                    raise RuntimeError(
                        "release-scoped Terraform output handoff is required when reading durable state"
                    )
                remote_outputs = _terraform_output_values(
                    module_dir=Path(args.terraform_module_dir).expanduser().resolve(),
                    terraform_bin=args.terraform_bin,
                )
                if remote_outputs != dict(lifecycle_outputs):
                    raise RuntimeError(
                        "durable Terraform outputs do not match the release output handoff"
                    )
                remote_state_verified = True
            except (RuntimeError, ValueError) as exc:
                print(f"ERROR: cannot read durable staging Terraform state: {exc}", file=sys.stderr)
                return 1
        if not args.dry_run and lifecycle_outputs is not None:
            try:
                stage_executor = make_live_rehearsal_executor(
                    lifecycle_outputs,
                    project_id=args.project_id,
                    region=args.region,
                    operator_identity=args.operator_identity,
                    cloud_sql_instance=args.cloud_sql_instance,
                    restore_ab_alembic_revision=args.restore_ab_alembic_revision,
                )
            except (RuntimeError, ValueError) as exc:
                print(f"ERROR: cannot initialize live staging rehearsal: {exc}", file=sys.stderr)
                return 1
        receipt = verify_ephemeral_staging(
            release_id=args.release_id,
            candidate_sha=args.candidate_sha,
            manifest_digest=args.manifest_digest,
            project_id=args.project_id,
            region=args.region,
            worker_image=args.worker_image,
            scheduler_image=args.scheduler_image,
            state_dir=Path(args.state_dir),
            dry_run=args.dry_run,
            stage_executor=stage_executor,
            operator_identity=args.operator_identity,
            lifecycle_outputs=lifecycle_outputs,
            remote_state_verified=remote_state_verified,
            receipt_path=getattr(args, "receipt", None),
            release_profile=args.release_profile,
            admitted_manifest_path=args.manifest,
            restore_ab_alembic_revision=args.restore_ab_alembic_revision,
        )
        print(json.dumps(receipt.to_dict(), indent=2))
        return 0 if receipt.success else 1

    elif args.command == "hold":
        created_dt = None
        if args.created_at:
            created_dt = parse_timestamp(args.created_at)
        remote_state_verified = False
        if args.terraform_backend_bucket or args.terraform_backend_prefix:
            try:
                backend_args = _terraform_backend_arguments(
                    backend_bucket=args.terraform_backend_bucket,
                    backend_prefix=args.terraform_backend_prefix,
                )
                module_path = Path(args.terraform_module_dir).expanduser().resolve()
                _run_terraform(
                    module_dir=module_path,
                    terraform_bin=args.terraform_bin,
                    arguments=["init", "-input=false", "-upgrade=false", *backend_args],
                )
                _terraform_state_pull(module_dir=module_path, terraform_bin=args.terraform_bin)
                remote_state_verified = True
            except (RuntimeError, ValueError) as exc:
                print(f"ERROR: cannot read durable staging Terraform state: {exc}", file=sys.stderr)
                return 1
        receipt = hold_ephemeral_staging(
            release_id=args.release_id,
            project_id=args.project_id,
            owner_task_id=args.owner_task_id,
            reason=args.reason,
            ttl_hours=args.ttl_hours,
            state_dir=Path(args.state_dir),
            created_at=created_dt,
            receipt_path=getattr(args, "receipt", None),
            require_live_state=True,
            remote_state_verified=remote_state_verified,
        )
        print(json.dumps(receipt.to_dict(), indent=2))
        return 0 if receipt.success else 1

    elif args.command == "cleanup":
        inventory = []
        if args.inventory_file:
            inventory = json.loads(Path(args.inventory_file).read_text(encoding="utf-8"))
        else:
            _, _, inventory_path = _terraform_state_paths(
                args.release_id,
                Path(args.state_dir).expanduser().resolve(),
            )
            if inventory_path.is_file():
                inventory = json.loads(inventory_path.read_text(encoding="utf-8"))

        deletion_executor = None
        if not args.dry_run:
            deletion_executor = make_terraform_deletion_executor(
                args.release_id,
                module_dir=Path(args.terraform_module_dir),
                state_dir=Path(args.state_dir),
                terraform_bin=args.terraform_bin,
                initialize=not args.skip_terraform_init,
                backend_bucket=args.terraform_backend_bucket,
                backend_prefix=args.terraform_backend_prefix,
            )

        receipt = cleanup_ephemeral_staging(
            release_id=args.release_id,
            project_id=args.project_id,
            resource_inventory=inventory,
            dry_run=args.dry_run,
            deletion_executor=deletion_executor,
            allow_empty=args.allow_empty,
        )
        if getattr(args, "receipt", None):
            out_path = Path(args.receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")

        print(json.dumps(receipt.to_dict(), indent=2))
        return 0 if receipt.success else 1

    elif args.command == "cleanup-restore-ab":
        verify_receipt = _read_json_object(Path(args.verify_receipt).expanduser().resolve())
        if verify_receipt is None:
            print(f"ERROR: verify receipt is missing or unreadable: {args.verify_receipt}", file=sys.stderr)
            return 1
        receipt = cleanup_restore_rehearsal_ab(
            verify_receipt,
            release_id=args.release_id,
            project_id=args.project_id,
            dry_run=args.dry_run,
        )
        if getattr(args, "receipt", None):
            out_path = Path(args.receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")
        print(json.dumps(receipt.to_dict(), indent=2))
        return 0 if receipt.success else 1

    elif args.command == "scan-orphans":
        if not (1 <= args.max_ttl_hours <= MAX_TTL_HOURS):
            print(
                f"ERROR: Invalid max_ttl_hours: {args.max_ttl_hours}. Must be between 1 and {MAX_TTL_HOURS} hours.",
                file=sys.stderr,
            )
            return 1
        inventory = json.loads(Path(args.inventory_file).read_text(encoding="utf-8"))
        deletion_executors: dict[str, Callable[[Mapping[str, Any]], bool]] = {}

        def orphan_deletion_executor(resource: Mapping[str, Any]) -> bool:
            target_id = str(resource.get("raw_release_id") or "").strip()
            if not target_id:
                raise RuntimeError(
                    "orphan resource has no authoritative raw_release_id for release-scoped cleanup"
                )
            executor = deletion_executors.get(target_id)
            if executor is None:
                backend_prefix = ""
                if args.terraform_backend_bucket or args.terraform_backend_prefix:
                    configured_prefix = args.terraform_backend_prefix.rstrip("/")
                    if configured_prefix.rsplit("/", 1)[-1] not in {
                        target_id,
                        release_label_value(target_id),
                    }:
                        configured_prefix = f"{configured_prefix}/{target_id}"
                    backend_prefix = configured_prefix
                executor = make_terraform_deletion_executor(
                    target_id,
                    module_dir=Path(args.terraform_module_dir),
                    state_dir=Path(args.state_dir),
                    terraform_bin=args.terraform_bin,
                    initialize=not args.skip_terraform_init,
                    backend_bucket=args.terraform_backend_bucket,
                    backend_prefix=backend_prefix,
                )
                deletion_executors[target_id] = executor
            return executor(resource)

        result = scan_orphans(
            project_id=args.project_id,
            resource_inventory=inventory,
            max_ttl_hours=args.max_ttl_hours,
            auto_cleanup=args.auto_cleanup,
            deletion_executor=orphan_deletion_executor if args.auto_cleanup else None,
        )
        print(json.dumps(result.to_dict(), indent=2))
        return 0 if result.failed_cleanups == 0 else 1

    elif args.command == "extend-ttl":
        curr_exp = parse_timestamp(args.current_expires_at)
        created_dt = parse_timestamp(args.created_at)
        res = extend_staging_ttl(
            release_id=args.release_id,
            extend_hours=args.extend_hours,
            reason=args.reason,
            owner=args.owner,
            current_expires_at=curr_exp,
            created_at=created_dt,
        )
        print(json.dumps(res, indent=2))
        return 0

    elif args.command == "validate-contract":
        errors = validate_module_contract(Path(args.module_dir))
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print("Ephemeral staging module contract is valid.")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
