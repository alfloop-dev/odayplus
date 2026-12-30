#!/usr/bin/env bash
#
# Deploy ODay Plus API/Web services and bounded worker/scheduler Cloud Run Jobs.
#
# The script is intentionally fail-closed. It will not build or deploy while
# the repository lacks a production database adapter, worker runtime, concrete
# live-provider adapters, or a non-seed Operator bootstrap.

set -euo pipefail

echo "=== Starting ODay Plus Cloud Run Deployment ==="

for cmd in python3 uv gcloud docker; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: required command '$cmd' is not installed." >&2
    exit 1
  fi
done

# Repository-aware validators import project runtime modules and dependencies.
# Always resolve them through uv.lock; the runner's system Python is reserved
# for the explicitly standard-library-only inline serializers below.
run_locked_python() {
  uv run --frozen python "$@"
}

: "${ODP_DEPLOY_ENV:?Error: ODP_DEPLOY_ENV is required.}"
if [ "${ODP_DEPLOY_ENV}" = "prod" ]; then
  export ODP_DEPLOY_ENV=production
fi
: "${ODAY_RELEASE_SHA:?Error: ODAY_RELEASE_SHA is required.}"
: "${API_SERVICE:?Error: API_SERVICE is required.}"
: "${WEB_SERVICE:?Error: WEB_SERVICE is required.}"
: "${MIGRATION_JOB:?Error: MIGRATION_JOB is required.}"
: "${WORKER_JOB:?Error: WORKER_JOB is required.}"
: "${SCHEDULER_JOB:?Error: SCHEDULER_JOB is required.}"
: "${WORKER_SCHEDULE_NAME:?Error: WORKER_SCHEDULE_NAME is required.}"
: "${SCHEDULER_SCHEDULE_NAME:?Error: SCHEDULER_SCHEDULE_NAME is required.}"
: "${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT:?Error: ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT is required.}"
: "${ODP_WORKER_CRON:?Error: ODP_WORKER_CRON is required.}"
: "${ODP_SCHEDULER_CRON:?Error: ODP_SCHEDULER_CRON is required.}"
: "${ODP_SCHEDULER_TIME_ZONE:?Error: ODP_SCHEDULER_TIME_ZONE is required.}"
: "${ODP_FORECAST_ENGINE:?Error: ODP_FORECAST_ENGINE is required for live deployments.}"

# Service-level minimum instances for the API and Web services, applied after
# promotion with the service update `--min` flag. A revision-level minimum
# would also keep every tagged candidate revision warm. Dev defaults to 1 because the API cold start was
# measured at ~24-29s (ODP-WEB-BOOTSTRAP-COLDSTART-001), longer than the Web
# BFF's 10s upstream timeout. Production owns its API and Web services here
# (not in infra/terraform), so it must keep at least two warm instances of each
# (owner decision 2026-11-20) and fails closed when the minimum is unset.
# Other environments change only when ODP_CLOUD_RUN_MIN_INSTANCES is set
# explicitly.
CLOUD_RUN_MIN_INSTANCES="${ODP_CLOUD_RUN_MIN_INSTANCES:-}"
if [ -z "${CLOUD_RUN_MIN_INSTANCES}" ] && [ "${ODP_DEPLOY_ENV}" = "dev" ]; then
  CLOUD_RUN_MIN_INSTANCES=1
fi
if [ -n "${CLOUD_RUN_MIN_INSTANCES}" ] && [[ ! "${CLOUD_RUN_MIN_INSTANCES}" =~ ^[0-9]+$ ]]; then
  echo "Error: ODP_CLOUD_RUN_MIN_INSTANCES must be a non-negative integer, got '${CLOUD_RUN_MIN_INSTANCES}'." >&2
  exit 1
fi
case "${ODP_DEPLOY_ENV}" in
  prod|production)
    if [ -z "${CLOUD_RUN_MIN_INSTANCES}" ] || [ "$((10#${CLOUD_RUN_MIN_INSTANCES}))" -lt 2 ]; then
      echo "Error: production requires ODP_CLOUD_RUN_MIN_INSTANCES of at least 2 warm API and Web instances, got '${CLOUD_RUN_MIN_INSTANCES}'." >&2
      exit 1
    fi
    ;;
esac
: "${ODP_FORECAST_MODEL:?Error: ODP_FORECAST_MODEL is required for live deployments.}"
: "${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT:?Error: ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT is required.}"

# ODP-DEV-ADMIN-RELEASE-READINESS-001: the acceptance scope the live gate holds
# this release to. The workflow reads it from the admitted manifest (it is
# sealed into the lease-bound digest); unset means the complete `full` scope.
# A narrowed profile is refused here, before the preflight and before any
# Cloud Run mutation, for anything but dev or without its sign-in inputs.
ODP_RELEASE_PROFILE="${ODP_RELEASE_PROFILE:-full}"
# Only the trusted foreground library supplies an inherited control descriptor.
# The ordinary workflow never sets this and never provisions an identity.
if [ -n "${ODP_DEV_SMOKE_FOREGROUND_FD:-}" ]; then
  if [ "${ODP_DEPLOY_ENV}" != "dev" ] || [ "${ODP_RELEASE_PROFILE}" != "dev-admin" ] \
    || [ -n "${ODP_DEV_ADMIN_CREDENTIAL_BUNDLE:-}" ]; then
    echo "Error: PROVISIONING_FOREGROUND_SCOPE_INVALID" >&2
    exit 1
  fi
  # This descriptor check imports only Python's standard library.
  python3 - <<'PY'
import os, socket, sys
try:
    s = socket.socket(fileno=int(os.environ["ODP_DEV_SMOKE_FOREGROUND_FD"]))
    s.getpeername()
    s.detach()
except Exception:
    sys.exit("Error: PROVISIONING_FOREGROUND_CHANNEL_INVALID")
PY
fi
case "${ODP_RELEASE_PROFILE}" in
  full)
    ;;
  dev-admin)
    if [ "${ODP_DEPLOY_ENV}" != "dev" ]; then
      echo "Error: release profile 'dev-admin' may only deploy to dev, not '${ODP_DEPLOY_ENV}'." >&2
      exit 1
    fi
    if [ -z "${ODP_DEV_ADMIN_CREDENTIAL_BUNDLE:-}" ] && [ -z "${ODP_DEV_SMOKE_FOREGROUND_FD:-}" ]; then
      ODP_DEV_ADMIN_USERNAME="${ODP_DEV_ADMIN_USERNAME:-${ODP_DEV_BOOTSTRAP_ADMIN_USERNAME:-}}"
      ODP_DEV_ADMIN_PASSWORD="${ODP_DEV_ADMIN_PASSWORD:-${ODP_DEV_BOOTSTRAP_ADMIN_PASSWORD:-}}"
      : "${ODP_DEV_ADMIN_USERNAME:?Error: the dev-admin profile requires ODP_DEV_ADMIN_USERNAME (the platform_admin account).}"
      : "${ODP_DEV_ADMIN_PASSWORD:?Error: the dev-admin profile requires ODP_DEV_ADMIN_PASSWORD (secret).}"
    fi
    : "${ODP_DEV_ADMIN_DENIED_OPERATOR_ROLE:?Error: the dev-admin profile requires ODP_DEV_ADMIN_DENIED_OPERATOR_ROLE (an operator role the account does not hold).}"
    export ODP_DEV_ADMIN_USERNAME ODP_DEV_ADMIN_PASSWORD
    ;;
  core-ops)
    # ODP-CORE-OPS-RELEASE-PROFILE-001: core operations ahead of trained models,
    # admissible to every environment. It takes none of dev-admin's sign-in
    # inputs; the live gate holds it to the missing-model refusal scope.
    case "${ODP_DEPLOY_ENV}" in
      dev|staging|production) ;;
      *)
        echo "Error: release profile 'core-ops' may only deploy to dev, staging or production, not '${ODP_DEPLOY_ENV}'." >&2
        exit 1
        ;;
    esac
    ;;
  *)
    echo "Error: unknown release profile '${ODP_RELEASE_PROFILE}'; expected full, dev-admin or core-ops." >&2
    exit 1
    ;;
esac
export ODP_RELEASE_PROFILE
# Validate a staged matched pair before cloud mutation. Never decode credentials
# into shell/argv/files/outputs; the gate reads the same bundle in its own memory.
# Nonempty malformed/wrong-environment bundles MUST NOT fall back to legacy inputs.
if [ -n "${ODP_DEV_ADMIN_CREDENTIAL_BUNDLE:-}" ]; then
  run_locked_python -c '
import os, sys
from delivery_toolchain.release.provision_dev_smoke import ProvisioningRefused, read_dev_credential_bundle
try:
    read_dev_credential_bundle(os.environ["ODP_DEV_ADMIN_CREDENTIAL_BUNDLE"],
        environment=os.environ["ODP_DEPLOY_ENV"], release_profile=os.environ["ODP_RELEASE_PROFILE"])
except ProvisioningRefused:
    sys.exit("Error: PROVISIONING_CREDENTIAL_BUNDLE_INVALID")
'
fi
PROD_API_AUDIENCE_ARGS=()
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  : "${ODP_PROD_DEPLOY_URL:?Error: ODP_PROD_DEPLOY_URL is required for production live E2E.}"
  : "${ODP_PROD_API_URL:?Error: ODP_PROD_API_URL is required for production live E2E.}"
  for production_url in "${ODP_PROD_DEPLOY_URL}" "${ODP_PROD_API_URL}"; do
    if [[ ! "${production_url}" =~ ^https://[^[:space:]]+$ ]]; then
      echo "Error: production live E2E URLs must be HTTPS custom domains." >&2
      exit 1
    fi
  done
  if [[ ! "${ODP_PROD_API_URL}" =~ ^https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]]; then
    echo "Error: ODP_PROD_API_URL must be the HTTPS API origin without a path or port." >&2
    exit 1
  fi
  if [[ ! "${ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET:-}" =~ ^[A-Za-z0-9_-]+:[1-9][0-9]*$ ]]; then
    echo "Error: production requires ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET as secret-name:numeric-version." >&2
    exit 1
  fi
  if [ -n "${ODP_PROD_API_INVOKER_GROUP:-}" ] && [[ ! "${ODP_PROD_API_INVOKER_GROUP}" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$ ]]; then
    echo "Error: ODP_PROD_API_INVOKER_GROUP must name an approved Google Group email." >&2
    exit 1
  fi
  # Monitoring reaches the managed HTTPS origin. The existing run.app
  # service audience remains valid for smoke and the Web BFF.
  PROD_API_AUDIENCE_ARGS=("--add-custom-audiences=${ODP_PROD_API_URL}")
fi

# Private-IP Cloud SQL is reached through the VPC. Keep the connectivity
# binding in this single release entrypoint so every service and job follows
# the same path. Two mutually exclusive binding modes are supported:
#
#   connector  -- Serverless VPC Access connector (dev / staging):
#                 ODP_CLOUD_RUN_VPC_CONNECTOR
#   direct-vpc -- Direct VPC egress, the architecture infra/terraform/cloud_run.tf
#                 declares for production (vpc_access.network_interfaces; the IaC
#                 creates no connector resource):
#                 ODP_PROD_VPC_NETWORK + ODP_PROD_VPC_SUBNETWORK
#
# Both modes require ODP_CLOUD_RUN_VPC_EGRESS. A half-configured mode, both
# modes at once (`--vpc-connector` and `--network` are mutually exclusive on
# Cloud Run), or an egress mode without a network binding all fail here,
# before any mutation, instead of at the first gcloud call.
CLOUD_RUN_VPC_MODE=""
if [ -n "${ODP_CLOUD_RUN_VPC_CONNECTOR:-}" ] && { [ -n "${ODP_PROD_VPC_NETWORK:-}" ] || [ -n "${ODP_PROD_VPC_SUBNETWORK:-}" ]; }; then
  echo "Error: ODP_CLOUD_RUN_VPC_CONNECTOR and ODP_PROD_VPC_NETWORK/ODP_PROD_VPC_SUBNETWORK are mutually exclusive; configure exactly one VPC binding mode." >&2
  exit 1
fi
if [ -n "${ODP_PROD_VPC_NETWORK:-}" ] && [ -z "${ODP_PROD_VPC_SUBNETWORK:-}" ]; then
  echo "Error: ODP_PROD_VPC_SUBNETWORK is required with ODP_PROD_VPC_NETWORK." >&2
  exit 1
fi
if [ -n "${ODP_PROD_VPC_SUBNETWORK:-}" ] && [ -z "${ODP_PROD_VPC_NETWORK:-}" ]; then
  echo "Error: ODP_PROD_VPC_NETWORK is required with ODP_PROD_VPC_SUBNETWORK." >&2
  exit 1
fi
if [ -n "${ODP_CLOUD_RUN_VPC_CONNECTOR:-}" ]; then
  CLOUD_RUN_VPC_MODE="connector"
elif [ -n "${ODP_PROD_VPC_NETWORK:-}" ]; then
  CLOUD_RUN_VPC_MODE="direct-vpc"
fi
if [ -n "${CLOUD_RUN_VPC_MODE}" ] && [ -z "${ODP_CLOUD_RUN_VPC_EGRESS:-}" ]; then
  echo "Error: ODP_CLOUD_RUN_VPC_EGRESS is required with the ${CLOUD_RUN_VPC_MODE} VPC binding." >&2
  exit 1
fi
if [ -n "${ODP_CLOUD_RUN_VPC_EGRESS:-}" ] && [ -z "${CLOUD_RUN_VPC_MODE}" ]; then
  echo "Error: ODP_CLOUD_RUN_VPC_CONNECTOR or ODP_PROD_VPC_NETWORK+ODP_PROD_VPC_SUBNETWORK is required with ODP_CLOUD_RUN_VPC_EGRESS." >&2
  exit 1
fi
if [ -n "${ODP_CLOUD_RUN_VPC_EGRESS:-}" ]; then
  case "${ODP_CLOUD_RUN_VPC_EGRESS}" in
    all|all-traffic|private-ranges-only)
      ;;
    *)
      echo "Error: unsupported ODP_CLOUD_RUN_VPC_EGRESS '${ODP_CLOUD_RUN_VPC_EGRESS}'. " \
        "Expected all, all-traffic, or private-ranges-only." >&2
      exit 1
      ;;
  esac
fi

# A provider-off Runtime Release must route all traffic through the VPC.
# `private-ranges-only` would leave public destinations on Cloud Run's direct
# egress path, so accepting it here would turn an absent endpoint into a false
# default-deny claim. Either binding mode satisfies the network half; the
# egress half must be ALL_TRAFFIC. This guard runs before the first Cloud Run
# mutation.
if [ "${ODP_EXTERNAL_PROVIDER_MODE:-}" = "disabled" ]; then
  if [ -z "${CLOUD_RUN_VPC_MODE}" ]; then
    echo "Error: sources-off deploy requires a VPC binding: ODP_CLOUD_RUN_VPC_CONNECTOR or ODP_PROD_VPC_NETWORK+ODP_PROD_VPC_SUBNETWORK." >&2
    exit 1
  fi
  : "${MANIFEST_DIGEST:?Error: sources-off deploy requires MANIFEST_DIGEST.}"
  if [[ ! "${MANIFEST_DIGEST}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Error: sources-off deploy requires an immutable MANIFEST_DIGEST." >&2
    exit 1
  fi
  case "${ODP_CLOUD_RUN_VPC_EGRESS:-}" in
    all|all-traffic)
      ;;
    *)
      echo "Error: sources-off deploy requires ALL_TRAFFIC VPC egress; got '${ODP_CLOUD_RUN_VPC_EGRESS:-}'." >&2
      exit 1
      ;;
  esac
fi

CLOUD_RUN_NETWORK_ARGS=()
case "${CLOUD_RUN_VPC_MODE}" in
  connector)
    CLOUD_RUN_NETWORK_ARGS+=("--vpc-connector=${ODP_CLOUD_RUN_VPC_CONNECTOR}")
    CLOUD_RUN_NETWORK_ARGS+=("--vpc-egress=${ODP_CLOUD_RUN_VPC_EGRESS}")
    ;;
  direct-vpc)
    CLOUD_RUN_NETWORK_ARGS+=("--network=${ODP_PROD_VPC_NETWORK}")
    CLOUD_RUN_NETWORK_ARGS+=("--subnet=${ODP_PROD_VPC_SUBNETWORK}")
    CLOUD_RUN_NETWORK_ARGS+=("--vpc-egress=${ODP_CLOUD_RUN_VPC_EGRESS}")
    ;;
esac
PROD_INGRESS_ARGS=()
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  if [ "${CLOUD_RUN_VPC_MODE}" != "direct-vpc" ] || [[ "${ODP_CLOUD_RUN_VPC_EGRESS:-}" != all && "${ODP_CLOUD_RUN_VPC_EGRESS:-}" != all-traffic ]]; then
    echo "Error: production smoke requires its Direct VPC network, subnet and all-traffic egress." >&2
    exit 1
  fi
  PROD_INGRESS_ARGS=(--ingress=internal-and-cloud-load-balancing)
fi
echo "Cloud Run VPC binding mode: ${CLOUD_RUN_VPC_MODE:-none}"

if [ -z "${ODP_SCHEDULED_INGESTION_TENANT_ID:-}" ] && [ -z "${ODP_TENANT_ID:-}" ]; then
  echo "Error: ODP_SCHEDULED_INGESTION_TENANT_ID or ODP_TENANT_ID is required." >&2
  exit 1
fi

case "${ODP_FORECAST_ENGINE}:${ODP_FORECAST_MODEL}" in
  statsforecast:seasonal_naive|statsforecast:auto_arima|statsforecast:auto_ets)
    ;;
  mlforecast:hist_gradient_boosting)
    ;;
  *)
    echo "Error: unsupported production ForecastOps binding " \
      "'${ODP_FORECAST_ENGINE}:${ODP_FORECAST_MODEL}'. " \
      "Expected statsforecast:{seasonal_naive,auto_arima,auto_ets} " \
      "or mlforecast:hist_gradient_boosting." >&2
    exit 1
    ;;
esac

# Password-first is the default and OIDC is optional, so the preflight, the Web
# secret bindings, and the Web runtime environment must all read one resolved
# mode. Resolve it before the preflight so a split configuration is rejected
# before anything is built or deployed.
source product_ops/deployment/auth_mode.sh
resolve_auth_mode
echo "Authentication mode: ${ODP_AUTH_MODE} (ODP_AUTH_OIDC_ENABLED=${ODP_AUTH_OIDC_ENABLED})."

PREFLIGHT_REPORT="${PREFLIGHT_REPORT:-.odp_data/deployment/cloud-run-preflight.json}"
SMOKE_REPORT="${SMOKE_REPORT:-.odp_data/deployment/cloud-run-smoke.json}"
MIGRATION_COMPAT_REPORT="${MIGRATION_COMPAT_REPORT:-.odp_data/deployment/cloud-run-migration-compatibility.json}"
# Bounded cold-start tolerance for the old-revision compatibility probes.
# Worst case per probe: 4 x 15s of attempts + 2s + 4s + 8s of backoff = 74s,
# hard-capped by the 120s deadline. See run_migration_compatibility_gate.
MIGRATION_COMPAT_TIMEOUT="${MIGRATION_COMPAT_TIMEOUT:-15}"
MIGRATION_COMPAT_RETRY_ATTEMPTS="${MIGRATION_COMPAT_RETRY_ATTEMPTS:-4}"
MIGRATION_COMPAT_RETRY_BACKOFF="${MIGRATION_COMPAT_RETRY_BACKOFF:-2}"
MIGRATION_COMPAT_RETRY_MAX_BACKOFF="${MIGRATION_COMPAT_RETRY_MAX_BACKOFF:-8}"
MIGRATION_COMPAT_RETRY_DEADLINE="${MIGRATION_COMPAT_RETRY_DEADLINE:-120}"
LIVE_E2E_REPORT="${LIVE_E2E_REPORT:-.odp_data/deployment/live-e2e-gate.json}"
PUBLIC_EGRESS_PROBE_REPORT="${PUBLIC_EGRESS_PROBE_REPORT:-.odp_data/deployment/public-egress-probe.json}"
JOB_REPORT_DIR="${JOB_REPORT_DIR:-.odp_data/deployment/cloud-run-jobs}"
source product_ops/deployment/cloud_run_release_traffic.sh

# A cancelled release exits through the same EXIT handler as a failed one, with
# the signal's status. Bash runs these traps after its foreground command, which
# can outlast the runner's 10-second kill, so the workflow's closing step can
# finish the trigger restore from the record kept here (see
# record_release_recovery). It starts before the preflight, so that step can
# also stop a script that outlived its cancelled step this early.
trap 'exit 130' INT
trap 'exit 143' TERM
SCHEDULER_RECOVERY_SCRATCH=""
SCHEDULER_RECOVERY_DIR="${ODP_SCHEDULER_RECOVERY_DIR:-}"
if [ -n "${SCHEDULER_RECOVERY_DIR}" ]; then
  start_release_recovery_record
fi

# #1783 contract §2-§4: production binds the pinned database secret to one
# read-back database_target (instance incl. createTime, database, DB user,
# numeric secret version), refuses competing Cloud Run / DB-user writers, and
# re-reads the same target before migration and before the traffic switch.
# ODP_EXPECTED_DATABASE_TARGET_DIGEST, when the admitted lease supplies one,
# must equal the read-back digest.
DATABASE_TARGET_ARGS=()
DATABASE_TARGET_REPORT_DIR="${DATABASE_TARGET_REPORT_DIR:-.odp_data/deployment/database-target}"
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  DATABASE_TARGET_ARGS=(--database-target)
  if [ -n "${ODP_EXPECTED_DATABASE_TARGET_DIGEST:-}" ]; then
    DATABASE_TARGET_ARGS+=(--expected-database-target-digest "${ODP_EXPECTED_DATABASE_TARGET_DIGEST}")
  fi
fi

echo "Running fail-closed live deployment preflight..."
run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py preflight \
  --environment "${ODP_DEPLOY_ENV}" \
  --release-sha "${ODAY_RELEASE_SHA}" \
  "${DATABASE_TARGET_ARGS[@]}" \
  --output "${PREFLIGHT_REPORT}"

# Re-read the production database_target with the same checks and require it
# to equal the target the preflight verified (and the admitted digest, if any).
# Callers guard on production so dev never references this function.
verify_database_target() {
  local stage="$1"
  echo "Re-reading the production database_target before ${stage}..."
  local -a expected=(--expected-database-target-report "${PREFLIGHT_REPORT}")
  if [ -n "${ODP_EXPECTED_DATABASE_TARGET_DIGEST:-}" ]; then
    expected+=(--expected-database-target-digest "${ODP_EXPECTED_DATABASE_TARGET_DIGEST}")
  fi
  mkdir -p "${DATABASE_TARGET_REPORT_DIR}"
  run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py database-target \
    "${expected[@]}" \
    --output "${DATABASE_TARGET_REPORT_DIR}/${stage}.json"
}

# No build, push, or Cloud Run mutation may occur above this line.

# ODP-CLOUD-RUN-REVISION-SUFFIX-PER-ATTEMPT-001: the API and Web revision name
# is `<service>-<suffix>`, and Cloud Run refuses a second revision of that name
# with a different configuration (ALREADY_EXISTS). staging/production pin the
# release SHA through the lease, so a SHA-only suffix made any retry of the
# same candidate -- e.g. after a corrected environment variable -- impossible
# (Runtime Release run 40598998837 attempt 2). The suffix therefore names the
# deployment attempt as well as the release:
#
#   GitHub Actions  <sha12>-r<GITHUB_RUN_ID>-a<GITHUB_RUN_ATTEMPT>
#   anywhere else   <sha12>-l<UTC epoch seconds>-p<deploy shell PID>  (e.g. the
#                   foreground dev smoke rollout, which refuses to run inside
#                   Actions)
#
# Two local attempts only share a suffix if they start in the same second with
# the same process id, and neither form can repeat the other. A repeat is not
# left to Cloud Run: assert_candidate_unused refuses it from the pre-deploy
# traffic snapshot, before the first Cloud Run mutation. Nothing reads the
# release back from the revision name: lineage and recovery use the
# `oday-release-sha` label and the candidate tag. Every revision name is checked
# against Cloud Run's 63-character DNS-label rule here, before any mutation.
# With an 11-digit run id and a 1-digit attempt the suffix is 28 characters, so
# service names up to 34 characters fit (dev `oday-api` and production
# `oday-prod-api` do).
release_revision_suffix() {
  local suffix service revision
  if [ "${GITHUB_ACTIONS:-}" = "true" ] || [ -n "${GITHUB_RUN_ID:-}" ] || [ -n "${GITHUB_RUN_ATTEMPT:-}" ]; then
    if [[ ! "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]*$ ]] || [[ ! "${GITHUB_RUN_ATTEMPT:-}" =~ ^[1-9][0-9]*$ ]]; then
      echo "Error: a GitHub Actions deployment requires numeric GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT to name its revisions; got '${GITHUB_RUN_ID:-}' and '${GITHUB_RUN_ATTEMPT:-}'." >&2
      return 1
    fi
    suffix="${ODAY_RELEASE_SHA:0:12}-r${GITHUB_RUN_ID}-a${GITHUB_RUN_ATTEMPT}"
  else
    suffix="${ODAY_RELEASE_SHA:0:12}-l$(date -u +%s)-p$$"
  fi
  for service in "$@"; do
    revision="${service}-${suffix}"
    if [ "${#revision}" -gt 63 ] || [[ ! "${revision}" =~ ^[a-z]([-a-z0-9]*[a-z0-9])?$ ]]; then
      echo "Error: Cloud Run revision name '${revision}' (${#revision} characters) is not a lowercase DNS label of at most 63 characters." >&2
      return 1
    fi
  done
  printf "%s" "${suffix}"
}
# The candidate tag names the attempt too. The serving Web's ODP_API_BASE_URL
# is the API candidate tag URL it was verified with, and `gcloud run deploy
# --tag` moves an existing tag onto the new revision (traffic.UpdateTags). A
# tag shared by every attempt of one release would therefore repoint the
# serving Web at an unverified API the moment the same release is redeployed,
# and a rollback, which restores traffic by revision name, would leave it
# there. A per-attempt tag never moves: the serving Web keeps the API it was
# verified with until the candidate is promoted, and still has it after a
# rollback. `candidate-<sha16>` stays the prefix (automatic_dev.serving_release
# reads the release from it); the 4 hex characters are the start of the
# suffix's SHA-256. A repeat is refused before any mutation, like a repeated
# suffix. The tagged URL host `<tag>---<service>-<10-character hash>-<region
# code>` is one DNS label, so the tag and service name together get at most
# 63 - 17 = 46 characters; the 31-character tag leaves production
# `oday-prod-api` (13) two to spare.
release_revision_tag() {
  local suffix="$1"
  shift
  local digest tag service
  digest="$(printf "%s" "${suffix}" | sha256sum)"
  tag="candidate-${ODAY_RELEASE_SHA:0:16}-${digest:0:4}"
  for service in "$@"; do
    if [ $((${#tag} + ${#service})) -gt 46 ]; then
      echo "Error: Cloud Run tag '${tag}' and service '${service}' exceed the 46 characters a tagged URL host allows." >&2
      return 1
    fi
  done
  printf "%s" "${tag}"
}
REVISION_SUFFIX="$(release_revision_suffix "${API_SERVICE}" "${WEB_SERVICE}")"
REVISION_TAG="$(release_revision_tag "${REVISION_SUFFIX}" "${API_SERVICE}" "${WEB_SERVICE}")"
API_REVISION_TAG="${REVISION_TAG}"
WEB_REVISION_TAG="${REVISION_TAG}"
release_job_name() {
  local base="$1"
  local suffix="-r-${ODAY_RELEASE_SHA:0:12}"
  local prefix_length=$((63 - ${#suffix}))
  printf "%s%s" "${base:0:${prefix_length}}" "${suffix}"
}
MIGRATION_CANDIDATE_JOB="$(release_job_name "${MIGRATION_JOB}")"
WORKER_CANDIDATE_JOB="$(release_job_name "${WORKER_JOB}")"
SCHEDULER_CANDIDATE_JOB="$(release_job_name "${SCHEDULER_JOB}")"
# These values are forwarded to the probe container so the receipt observed in
# Cloud Logging is bound to the exact admitted release and the job's resolved
# network setting. The local evidence file is copied from that runtime receipt;
# it is not a second, locally asserted probe result.
export ODP_RELEASE_MANIFEST_DIGEST="${MANIFEST_DIGEST:-}"
export ODP_CLOUD_RUN_JOB_NAME="${WORKER_CANDIDATE_JOB}"
REGISTRY_HOST="${GCP_REGION}-docker.pkg.dev"
REPO_PATH="${REGISTRY_HOST}/${GCP_PROJECT}/${GCP_AR_REPO}"
if [ "${ODP_DEPLOY_BY_DIGEST:-false}" = "true" ]; then
  : "${API_IMAGE:?Error: API_IMAGE is required for deploy-by-digest.}"
  : "${WEB_IMAGE:?Error: WEB_IMAGE is required for deploy-by-digest.}"
  : "${WORKER_IMAGE:?Error: WORKER_IMAGE is required for deploy-by-digest.}"
  : "${SCHEDULER_IMAGE:?Error: SCHEDULER_IMAGE is required for deploy-by-digest.}"
  for image in "${API_IMAGE}" "${WEB_IMAGE}" "${WORKER_IMAGE}" "${SCHEDULER_IMAGE}"; do
    if [[ ! "${image}" =~ ^[^[:space:]]+@sha256:[0-9a-f]{64}$ ]]; then
      echo "Error: deploy-by-digest requires immutable image reference, got '${image}'." >&2
      exit 1
    fi
  done
  # ODP-PROD-IMAGE-PROMOTION-001: production runs only images in its own
  # Artifact Registry. The workflow promotes the staging-built images there by
  # digest before calling this script; a reference into any other project
  # (the staging registry included) would make production depend on it.
  case "${ODP_DEPLOY_ENV}" in
    prod|production)
      for image in "${API_IMAGE}" "${WEB_IMAGE}" "${WORKER_IMAGE}" "${SCHEDULER_IMAGE}"; do
        if [[ "${image}" != "${REPO_PATH}/"* ]]; then
          echo "Error: production deploys only images in its own registry ${REPO_PATH}; got '${image}'. Promote the image by digest first." >&2
          exit 1
        fi
      done
      ;;
  esac
else
  case "${ODP_DEPLOY_ENV}" in
    prod|production)
      echo "Error: production deployment requires ODP_DEPLOY_BY_DIGEST=true and immutable image references." >&2
      exit 1
      ;;
  esac
  IMAGE_TAG="${IMAGE_TAG:-${ODP_DEPLOY_ENV}-${ODAY_RELEASE_SHA}}"
  API_IMAGE="${REPO_PATH}/${API_SERVICE}:${IMAGE_TAG}"
  WEB_IMAGE="${REPO_PATH}/${WEB_SERVICE}:${IMAGE_TAG}"
  WORKER_IMAGE="${REPO_PATH}/${WORKER_JOB}:${IMAGE_TAG}"
  SCHEDULER_IMAGE="${REPO_PATH}/${SCHEDULER_JOB}:${IMAGE_TAG}"
fi

echo "Deployment details:"
echo "  Environment:      ${ODP_DEPLOY_ENV}"
echo "  Release SHA:      ${ODAY_RELEASE_SHA}"
echo "  Revision Suffix:  ${REVISION_SUFFIX}"
echo "  Revision Tag:     ${REVISION_TAG}"
echo "  GCP Project:      ${GCP_PROJECT}"
echo "  GCP Region:       ${GCP_REGION}"
echo "  Artifact Repo:    ${GCP_AR_REPO}"
echo "  API Service:      ${API_SERVICE}"
echo "  Web Service:      ${WEB_SERVICE}"
echo "  Migration Job:    ${MIGRATION_JOB}"
echo "  Worker Job:       ${WORKER_JOB}"
echo "  Scheduler Job:    ${SCHEDULER_JOB}"
echo "  Runtime Mode:     live / production / PostgreSQL"
echo "----------------------------------------------"

# Outside the workflow the recovery record is a private temporary directory,
# removed on exit unless the triggers are left unsettled.
if [ -z "${SCHEDULER_RECOVERY_DIR}" ]; then
  SCHEDULER_RECOVERY_SCRATCH="$(mktemp -d)"
  SCHEDULER_RECOVERY_DIR="${SCHEDULER_RECOVERY_SCRATCH}"
  start_release_recovery_record
fi
API_ENV_FILE="$(mktemp)"
WEB_ENV_FILE="$(mktemp)"
API_TRAFFIC_SNAPSHOT="$(mktemp)"
WEB_TRAFFIC_SNAPSHOT="$(mktemp)"
API_CANDIDATE_DESCRIPTION="$(mktemp)"
WEB_CANDIDATE_DESCRIPTION="$(mktemp)"
SCHEDULER_TRIGGER_SNAPSHOT="$(mktemp)"
WORKER_TRIGGER_SNAPSHOT="$(mktemp)"
ROLLBACK_ARMED=false
SCHEDULER_ROLLBACK_ARMED=false
DEPLOYMENT_COMMITTED=false
ACTIVE_PRIVATE_SMOKE_JOB=""
PRIVATE_SMOKE_SCRATCH=""
cleanup() {
  rm -f \
    "${API_ENV_FILE}" \
    "${WEB_ENV_FILE}" \
    "${API_TRAFFIC_SNAPSHOT}" \
    "${WEB_TRAFFIC_SNAPSHOT}" \
    "${API_CANDIDATE_DESCRIPTION}" \
    "${WEB_CANDIDATE_DESCRIPTION}" \
    "${SCHEDULER_TRIGGER_SNAPSHOT}" \
    "${WORKER_TRIGGER_SNAPSHOT}"
}
handle_deployment_exit() {
  local status=$?
  local rollback_status=0
  local recovery_mode="unknown"
  # A second signal must not cut the recovery short.
  trap '' INT TERM
  trap - EXIT
  set +e
  if [ "${status}" -ne 0 ] \
    && [ "${ROLLBACK_ARMED}" = "true" ] \
    && [ "${DEPLOYMENT_COMMITTED}" != "true" ]; then
    if recovery_mode="$(release_recovery_mode "${API_TRAFFIC_SNAPSHOT}" "${WEB_TRAFFIC_SNAPSHOT}")"; then
      :
    else
      echo "Error: previous-release state could not be determined; no recovery mode is claimed." >&2
    fi
    if [ "${recovery_mode}" = "initial-release-cleanup" ]; then
      echo "Deployment failed on the first release into this target." >&2
      echo "There is no previous release to roll back to; recovery is deleting the candidate and holding zero traffic." >&2
    elif [ "${recovery_mode}" = "rollback" ]; then
      echo "Deployment failed; restoring the recorded API/Web traffic split." >&2
    fi
    rollback_release_traffic \
      "${API_SERVICE}" \
      "${API_TRAFFIC_SNAPSHOT}" \
      "${WEB_SERVICE}" \
      "${WEB_TRAFFIC_SNAPSHOT}" || rollback_status=$?
    if [ "${recovery_mode}" = "initial-release-cleanup" ]; then
      cleanup_initial_release_candidates \
        "${MIGRATION_CANDIDATE_JOB}" \
        "${WORKER_CANDIDATE_JOB}" \
        "${SCHEDULER_CANDIDATE_JOB}" || rollback_status=$?
    fi
    if [ "${rollback_status}" -ne 0 ]; then
      if [ "${recovery_mode}" = "initial-release-cleanup" ]; then
        echo "Error: one or more Cloud Run recovery actions failed." >&2
      else
        echo "Error: one or more Cloud Run traffic restores failed." >&2
      fi
    fi
    if [ "${SCHEDULER_ROLLBACK_ARMED}" = "true" ]; then
      echo "Restoring the recorded Cloud Scheduler trigger targets." >&2
      if restore_scheduler_triggers "${UNFINISHED_MIGRATION_JOB:-}" \
        "${SCHEDULER_SCHEDULE_NAME}" "${SCHEDULER_TRIGGER_SNAPSHOT}" \
        "${WORKER_SCHEDULE_NAME}" "${WORKER_TRIGGER_SNAPSHOT}"; then
        record_release_recovery phase restored
      else
        rollback_status=1
      fi
      if [ "${rollback_status}" -ne 0 ]; then
        echo "Error: one or more Cloud Scheduler trigger restores failed." >&2
      fi
    fi
  fi
  # Dev and offline callers can exit without creating private smoke resources.
  if [ -n "${ACTIVE_PRIVATE_SMOKE_JOB:-}" ]; then
    delete_candidate_job "${ACTIVE_PRIVATE_SMOKE_JOB}" || status=1
  fi
  if [ -n "${PRIVATE_SMOKE_SCRATCH:-}" ]; then
    rm -rf -- "${PRIVATE_SMOKE_SCRATCH}"
  fi
  if [ -n "${SCHEDULER_RECOVERY_SCRATCH:-}" ]; then
    if [ "$(cat "${SCHEDULER_RECOVERY_SCRATCH}/phase" 2>/dev/null)" = "pausing" ]; then
      echo "Error: triggers are not settled; the recovery record is kept in ${SCHEDULER_RECOVERY_SCRATCH}." >&2
    else
      rm -rf -- "${SCHEDULER_RECOVERY_SCRATCH}"
    fi
  fi
  cleanup
  exit "${status}"
}
trap handle_deployment_exit EXIT
mkdir -p "${JOB_REPORT_DIR}"

# Production forwards the verified database_target's database and DB user so
# the migration and every runtime check their own session before the first
# write. They come from the preflight report, never from a second variable.
DATABASE_TARGET_SOURCE=""
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  DATABASE_TARGET_SOURCE="${PREFLIGHT_REPORT}"
fi
# This deterministic serializer imports only Python's standard library.
ODP_DATABASE_TARGET_REPORT="${DATABASE_TARGET_SOURCE}" python3 - "${API_ENV_FILE}" <<'PY'
import json
import os
import sys

keys = [
    "ODAY_RELEASE_SHA",
    "ODP_DEPLOY_ENV",
    "ODP_RELEASE_PROFILE",
    "ODP_REQUIRE_LIVE_DATA",
    "ODP_DATA_BINDING_MODE",
    "ODP_PRODUCT_MODE",
    "ODP_FORECAST_ENGINE",
    "ODP_FORECAST_MODEL",
    "ODP_EXTERNAL_PROVIDER_MODE",
    "ODP_CLOUD_RUN_VPC_EGRESS",
    "ODP_RELEASE_MANIFEST_DIGEST",
    "ODP_CLOUD_RUN_JOB_NAME",
    "ODP_PERSISTENCE",
    "ODP_OBJECT_STORE",
    "ODP_SNAPSHOT_BUCKET",
    "ODP_AUDIT_WORM_SINK_URI",
    "ODP_AUDIT_WORM_WRITER_SERVICE_ACCOUNT",
    "ODP_AUDIT_WORM_RECOVERY_SERVICE_ACCOUNT",
    "MLFLOW_TRACKING_URI",
    "ODP_MLFLOW_CLOUD_RUN_AUDIENCE",
    "ODP_COMPETITOR_MANUAL_SOURCE_STATUS",
    "ODP_AUTH_ISSUER",
    "ODP_AUTH_AUDIENCES",
    "ODP_AUTH_JWKS_URI",
    "ODP_AUTH_LOCAL_ISSUER",
    "ODP_AUTH_LOCAL_AUDIENCES",
    # The resolved auth mode travels to the API too. The boundary reads it as
    # the authoritative "is the OIDC provider on?" gate, so an API that never
    # received it would keep trusting OIDC tokens for a password-first release
    # (ODP-WEB-LOCAL-AUTH-API-TRUST-001). resolve_auth_mode has already run, so
    # this is the resolved mode and not a raw operator input; the legacy
    # ODP_AUTH_OIDC_ENABLED alias is deliberately not forwarded, because a pair
    # that arrives split is a configuration the boundary would have to refuse.
    "ODP_AUTH_MODE",
    # True service/OIDC runtime env separation (ODP-WEB-LOCAL-AUTH-API-TRUST-001).
    # These separated variables let config_from_env route each issuer path
    # deterministically. The legacy ODP_AUTH_ISSUER / _JWKS_URI / _AUDIENCES
    # stay present as migration aliases.
    "ODP_AUTH_SERVICE_ISSUER",
    "ODP_AUTH_SERVICE_JWKS_URI",
    "ODP_AUTH_SERVICE_AUDIENCES",
    "ODP_AUTH_OIDC_ISSUER",
    "ODP_AUTH_OIDC_JWKS_URI",
    "ODP_AUTH_OIDC_AUDIENCES",
    "ODP_AUTH_SUBJECT_ROLE_BINDINGS",
    "ODP_SCHEDULED_INGESTION_TENANT_ID",
    "ODP_TENANT_ID",
    # Where the API reads published data products (see
    # API_PUBLISHED_PRODUCTS_ARGS). The Jobs share this file but read neither.
    "ODAY_PUBLISHED_PRODUCTS_ROOT",
    "ODAY_PUBLISHED_PRODUCTS_PREFIX",
]
payload = {key: os.environ[key] for key in keys if key in os.environ}
# Keep the local issuer contract explicit in the API manifest. The plain
# signing-key binding is interpreted as kid=local-default by the API resolver.
payload["ODP_AUTH_LOCAL_ISSUER"] = os.environ.get(
    "ODP_AUTH_LOCAL_ISSUER", "urn:odp:identity:local"
)
payload["ODP_AUTH_LOCAL_AUDIENCES"] = os.environ.get(
    "ODP_AUTH_LOCAL_AUDIENCES", os.environ.get("ODP_AUTH_AUDIENCES", "")
)
tenant_id = os.environ.get("ODP_SCHEDULED_INGESTION_TENANT_ID") or os.environ.get("ODP_TENANT_ID")
if not tenant_id:
    raise ValueError("ODP_SCHEDULED_INGESTION_TENANT_ID or ODP_TENANT_ID is required for Cloud Run deployment")
payload["ODP_SCHEDULED_INGESTION_TENANT_ID"] = tenant_id
payload["ODP_TENANT_ID"] = tenant_id
payload["ODAY_ENV"] = os.environ["ODP_DEPLOY_ENV"]
payload["ODP_ENV"] = os.environ["ODP_DEPLOY_ENV"]
database_target_report = os.environ.get("ODP_DATABASE_TARGET_REPORT", "")
if database_target_report:
    with open(database_target_report, encoding="utf-8") as handle:
        verified = json.load(handle)
    target = verified.get("database_target") if verified.get("ok") is True else None
    if not isinstance(target, dict) or target.get("schema") != "odp.database_target.v1":
        raise ValueError("production requires the verified database_target from the preflight report")
    payload["ODAY_EXPECTED_DATABASE"] = target["database"]
    payload["ODAY_EXPECTED_DB_USER"] = target["db_user"]
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"), sort_keys=True)
PY

gcloud auth configure-docker "${REGISTRY_HOST}" --quiet

build_publish_sign() {
  local name="$1" binding="$2" dockerfile="$3"
  local image="${!binding}" digest_ref
  shift 3
  if [ "${ODP_DEPLOY_BY_DIGEST:-false}" = "true" ]; then
    digest_ref="$(resolve_image_digest "${image}")" || return 1
    printf -v "${binding}" '%s' "${digest_ref}"
    echo "Deploy-by-digest: skipping build for ${name} image (${digest_ref})."
    return 0
  fi
  if [ "${ODP_SKIP_BUILD:-false}" != "true" ]; then
    echo "Building and publishing ${name} image..."
    # --provenance=false keeps a single-platform manifest (not an OCI index)
    # so the digest matches what Cloud Run records for the running image.
    docker build --platform linux/amd64 --provenance=false \
      --label "org.opencontainers.image.revision=${ODAY_RELEASE_SHA}" \
      --label "com.oday-plus.data-binding=live" "$@" -t "${image}" -f "${dockerfile}" . || return 1
    docker push "${image}" || return 1
  fi
  digest_ref="$(resolve_image_digest "${image}")" || {
    echo "Error: cannot resolve the immutable ${name} image from Artifact Registry." >&2
    return 1
  }
  if ! command -v cosign >/dev/null 2>&1; then
    echo "Error: cosign is required to verify the immutable image." >&2
    return 1
  fi
  if [ "${ODP_SKIP_BUILD:-false}" != "true" ]; then
    cosign sign --yes "${digest_ref}" || return 1
  fi
  CI=true ./delivery_toolchain/security/sign_images.sh verify "${digest_ref}" || return 1
  printf -v "${binding}" '%s' "${digest_ref}"
}

build_publish_sign "API" API_IMAGE "infra/docker/api.Dockerfile"
build_publish_sign "worker" WORKER_IMAGE "infra/docker/worker.Dockerfile"
build_publish_sign "scheduler" SCHEDULER_IMAGE "infra/docker/scheduler.Dockerfile"

API_SECRET_BINDINGS="ODAY_DATABASE_URL=${ODAY_DATABASE_URL_SECRET}"
API_SECRET_BINDINGS+=",ODP_AUTH_PRINCIPAL_MAP=${ODP_AUTH_PRINCIPAL_MAP_SECRET}"
API_SECRET_BINDINGS+=",ODP_IDENTITY_TOKEN_SIGNING_KEY=${ODP_IDENTITY_TOKEN_SIGNING_KEY_SECRET}"
API_SERVICE_SECRET_BINDINGS="${API_SECRET_BINDINGS}"
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  API_SERVICE_SECRET_BINDINGS+=",ODP_INTAKE_CURSOR_SIGNING_KEY=${ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET}"
fi
WEB_SECRET_BINDINGS="ODAY_DATABASE_URL=${ODAY_DATABASE_URL_SECRET}"
WEB_SECRET_BINDINGS+=",ODP_WEB_SESSION_SECRET=${ODP_WEB_SESSION_SECRET_SECRET}"
# The API and Web must consume the same Secret Manager version. The API
# resolver assigns a plain key this task's canonical kid, local-default.
WEB_SECRET_BINDINGS+=",ODP_IDENTITY_TOKEN_SIGNING_KEY=${ODP_IDENTITY_TOKEN_SIGNING_KEY_SECRET}"
# Only the enabled provider's secrets reach Cloud Run. resolve_auth_mode has
# already proven ODP_WEB_OIDC_CLIENT_SECRET_SECRET is set whenever OIDC is on.
if [ "${ODP_AUTH_OIDC_ENABLED}" = "true" ]; then
  WEB_SECRET_BINDINGS+=",ODP_WEB_OIDC_CLIENT_SECRET=${ODP_WEB_OIDC_CLIENT_SECRET_SECRET}"
fi

# gcloud's shortcut for describing a job's newest execution only exists on
# recent releases, so job proof capture used to depend on the runner's CLI
# version. Resolve the newest execution through the version-stable
# `executions list` surface and then describe it by its exact name.
# Resolution is fail-closed: an empty, malformed, or ambiguous list aborts
# before any receipt is written.
capture_latest_execution() {
  local job="$1"
  local execution_file="$2"
  local list_file="${execution_file%.json}-list.json"
  local execution_name
  if ! gcloud run jobs executions list \
    --job="${job}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format=json >"${list_file}"; then
    return 1
  fi
  if ! execution_name="$(run_locked_python \
    product_ops/deployment/validate_cloud_run_live_deployment.py resolve-latest-execution \
    --executions="${list_file}" \
    --job="${job}")"; then
    return 1
  fi
  if [ -z "${execution_name}" ]; then
    echo "Error: latest Cloud Run Job execution name resolved empty." >&2
    return 1
  fi
  if ! gcloud run jobs executions describe "${execution_name}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format=json >"${execution_file}"; then
    return 1
  fi
  if [ "${3:-false}" = "true" ]; then
    printf '%s\n' "${execution_name}"
  fi
}

read_job_execution_logs() {
  local job="$1" execution="$2"
  gcloud logging read \
    "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${job}\" AND resource.labels.location=\"${GCP_REGION}\" AND labels.\"run.googleapis.com/execution_name\"=\"${execution}\"" \
    --project="${GCP_PROJECT}" --freshness=10m --limit=100 --format=json
}

# Dev only: copy the read-only acceptance prerequisite counts the migration Job
# printed into the Job report directory and this log. It is a report, not a
# gate: every failure is recorded as "unknown" and the deployment continues.
capture_acceptance_prerequisite_counts() {
  [ "${ODP_DEPLOY_ENV}" = "dev" ] || return 0
  local report="${JOB_REPORT_DIR}/acceptance-prerequisite-counts.json"
  local logs_file="${JOB_REPORT_DIR}/acceptance-prerequisite-logs.json"
  local execution="" attempt status reason="execution_unreadable"
  execution="$(run_locked_python -c \
    'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["metadata"]["name"])' \
    "${JOB_REPORT_DIR}/migration-execution.json")" || execution=""
  # Cloud Logging may show the receipt a few seconds after the Job has ended.
  for attempt in 1 2 3 4 5 6; do
    [ -n "${execution}" ] || break
    if ! read_job_execution_logs "${MIGRATION_CANDIDATE_JOB}" "${execution##*/}" >"${logs_file}"; then
      reason="log_read_failed"
      break
    fi
    status=0
    run_locked_python - "${logs_file}" "${report}" "${ODAY_RELEASE_SHA}" <<'PY' || status=$?
import json
import sys


def receipt(entry):
    payload = entry.get("jsonPayload")
    if payload is None:
        try:
            payload = json.loads(entry.get("textPayload") or "null", parse_float=whole)
        except ValueError:
            return None
    kind = payload.get("receipt_kind") if isinstance(payload, dict) else None
    return payload if kind == "acceptance_prerequisite_counts" else None


def whole(number):  # Cloud Logging stores JSON numbers as doubles.
    return int(float(number))


with open(sys.argv[1], encoding="utf-8") as handle:
    found = [item for item in map(receipt, json.load(handle, parse_float=whole)) if item]
if not found:
    raise SystemExit(3)
if len(found) != 1 or found[0].get("release_sha") != sys.argv[3] or found[0].get("environment") != "dev":
    raise SystemExit("acceptance prerequisite receipt does not match this release")
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    handle.write(json.dumps(found[0], sort_keys=True) + "\n")
PY
    case "${status}" in
      0) reason="" ;;
      3) reason="receipt_not_visible" ;;
      *) reason="receipt_rejected" ;;
    esac
    [ "${status}" -eq 3 ] && [ "${attempt}" -lt 6 ] || break
    sleep 5
  done
  rm -f -- "${logs_file}"
  if [ -n "${reason}" ]; then
    printf '{"readback_error": "%s", "receipt_kind": "acceptance_prerequisite_counts", "release_sha": "%s", "schema_version": 1, "status": "unknown"}\n' \
      "${reason}" "${ODAY_RELEASE_SHA}" >"${report}" || return 1
  fi
  echo "Acceptance prerequisite counts (${report}):"
  cat "${report}"
}

run_private_release_smoke() {
  local phase="$1" output="$2" api_audience="$3" web_audience="$4" runtime_env="$5" correlation="$6"
  shift 6
  local job="odp-smoke-${phase%%-*}-${REVISION_TAG}" execution attempt status
  if [[ ! "${job}" =~ ^[a-z][a-z0-9-]{0,61}[a-z0-9]$ ]]; then
    echo "Error: invalid production smoke Job name." >&2
    return 1
  fi
  rm -f -- "${output}"
  PRIVATE_SMOKE_SCRATCH="$(mktemp -d)"
  run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py private-smoke-input \
    --output="${PRIVATE_SMOKE_SCRATCH}/env.json" --api-audience="${api_audience}" \
    --web-audience="${web_audience}" --runtime-env-file="${runtime_env}" \
    -- "${phase}" "$@" --correlation-id "${correlation}"
  gcloud run jobs create "${job}" --image="${API_IMAGE}" \
    --service-account="${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}" --command=python \
    --args=product_ops/deployment/validate_cloud_run_live_deployment.py,private-smoke-job \
    --env-vars-file="${PRIVATE_SMOKE_SCRATCH}/env.json" --labels="oday-release-sha=${ODAY_RELEASE_SHA}" \
    --tasks=1 --max-retries=0 --task-timeout=20m "${CLOUD_RUN_NETWORK_ARGS[@]}" \
    --project="${GCP_PROJECT}" --region="${GCP_REGION}" --quiet
  ACTIVE_PRIVATE_SMOKE_JOB="${job}"
  gcloud run jobs execute "${job}" --wait --project="${GCP_PROJECT}" --region="${GCP_REGION}" --quiet
  execution="$(capture_latest_execution "${job}" "${PRIVATE_SMOKE_SCRATCH}/execution.json" true)"
  execution="${execution##*/}"
  if [[ ! "${execution}" =~ ^[a-z][a-z0-9-]+$ ]]; then
    echo "Error: invalid production smoke execution name." >&2
    return 1
  fi
  verify_release_job "${job}" "${API_IMAGE}" "${ODAY_RELEASE_SHA}" "${execution}"
  for attempt in 1 2 3 4 5 6; do
    read_job_execution_logs "${job}" "${execution}" >"${PRIVATE_SMOKE_SCRATCH}/logs.json"
    if run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py private-smoke-receipt \
      --logs="${PRIVATE_SMOKE_SCRATCH}/logs.json" --job="${job}" --execution="${execution}" \
      --release-sha="${ODAY_RELEASE_SHA}" --manifest-digest="${MANIFEST_DIGEST}" \
      --phase="${phase}" --correlation-id="${correlation}" --output="${output}"; then
      delete_candidate_job "${job}"
      ACTIVE_PRIVATE_SMOKE_JOB=""
      rm -rf -- "${PRIVATE_SMOKE_SCRATCH}"
      PRIVATE_SMOKE_SCRATCH=""
      return 0
    else
      status=$?
    fi
    if [ "${status}" -ne 3 ] || [ "${attempt}" -eq 6 ]; then
      echo "Error: production smoke Job did not deliver a verified receipt." >&2
      return 1
    fi
    sleep 5
  done
}

capture_job_proof() {
  local kind="$1"
  local job="$2"
  local image="$3"
  local description_file="${JOB_REPORT_DIR}/${kind}-job.json"
  local execution_file="${JOB_REPORT_DIR}/${kind}-execution.json"
  gcloud run jobs describe "${job}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format=json >"${description_file}"
  capture_latest_execution "${job}" "${execution_file}"
  run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py jobs-smoke \
    --job-kind="${kind}" \
    --job-description="${description_file}" \
    --execution="${execution_file}" \
    --expected-sha="${ODAY_RELEASE_SHA}" \
    --expected-image="${image}" \
    --expected-job="projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${job}" \
    --output="${JOB_REPORT_DIR}/${kind}-validation.json"
}

execute_job() {
  local kind="$1"
  local job="$2"
  local image
  case "${kind}" in
    migration) image="${WORKER_IMAGE}" ;;
    scheduler) image="${SCHEDULER_IMAGE}" ;;
    worker) image="${WORKER_IMAGE}" ;;
    *) return 1 ;;
  esac
  shift 2
  verify_release_job "${job}" "${image}" "${ODAY_RELEASE_SHA}" || return 1
  echo "Executing ${kind} Cloud Run Job..."
  if ! gcloud run jobs execute "${job}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --wait \
    --quiet \
    "$@"; then
    # Best-effort forensic capture only; the failure below still stops the
    # deployment and falls through to the rollback trap.
    capture_latest_execution "${job}" "${JOB_REPORT_DIR}/${kind}-execution.json" || true
    echo "Error: ${kind} Cloud Run Job failed; deployment stopped." >&2
    return 1
  fi
  capture_job_proof "${kind}" "${job}" "${image}"
}

write_public_egress_probe_receipt() {
  local result="$1"
  local reason="$2"
  local actual_egress="$3"
  local execution="$4"
  mkdir -p "$(dirname "${PUBLIC_EGRESS_PROBE_REPORT}")"
  run_locked_python - "${PUBLIC_EGRESS_PROBE_REPORT}" "${result}" "${reason}" \
    "${actual_egress}" "${execution}" <<'PY'
import json
import hashlib
import os
import sys
from datetime import UTC, datetime

core = {
    "expected": "denied",
    "reason": sys.argv[3],
    "receipt_kind": "public_egress_probe",
    "result": sys.argv[2],
    "vpc_egress": sys.argv[4],
}
core_json = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
receipt_digest = "sha256:" + hashlib.sha256(core_json.encode("utf-8")).hexdigest()
payload = {
    "schema_version": 1,
    "receipt_kind": "public_egress_probe",
    "secret_values_redacted": True,
    "candidate_sha": os.environ["ODAY_RELEASE_SHA"],
    "manifest_digest": os.environ.get("ODP_RELEASE_MANIFEST_DIGEST", ""),
    "job": os.environ["ODP_CLOUD_RUN_JOB_NAME"],
    "probe_url": "https://example.com/",
    "expected": "denied",
    **core,
    "receipt_content_digest": receipt_digest,
    "execution": sys.argv[5],
    "recorded_at": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
}
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
    handle.write("\n")
PY
}

capture_public_egress_probe_receipt() {
  local expected_egress="$1"
  local execution_file="${PUBLIC_EGRESS_PROBE_REPORT%.json}-execution.json"
  local logs_file="${PUBLIC_EGRESS_PROBE_REPORT%.json}-logs.json"
  local execution_name attempt receipt_status
  if ! capture_latest_execution "${WORKER_CANDIDATE_JOB}" "${execution_file}"; then
    echo "Error: unable to read back the public egress probe execution." >&2
    return 1
  fi
  if ! execution_name="$(run_locked_python - "${execution_file}" <<'PY'
import json
import sys

payload = json.load(open(sys.argv[1], encoding="utf-8"))
name = payload.get("metadata", {}).get("name") or payload.get("name")
if not isinstance(name, str) or not name.strip():
    raise SystemExit("execution readback has no name")
print(name)
PY
)"; then
    echo "Error: public egress probe execution readback has no name." >&2
    return 1
  fi
  # Execution completion does not guarantee Cloud Logging ingestion is visible.
  # Re-read only missing receipts for this exact execution, at most six times;
  # invalid/duplicate receipts and read errors still fail immediately.
  for attempt in 1 2 3 4 5 6; do
  if ! read_job_execution_logs "${WORKER_CANDIDATE_JOB}" "${execution_name##*/}" >"${logs_file}"; then
    echo "Error: unable to read the public egress probe runtime receipt from Cloud Logging." >&2
    return 1
  fi
  if run_locked_python - "${logs_file}" "${PUBLIC_EGRESS_PROBE_REPORT}" \
    "${ODAY_RELEASE_SHA}" "${MANIFEST_DIGEST}" "${WORKER_CANDIDATE_JOB}" \
    "${expected_egress}" <<'PY'
import json
import re
import sys
from pathlib import Path

from product_ops.deployment.release_manifest import validate_sources_off_probe_receipt


def receipts(value):
    if isinstance(value, dict):
        if value.get("receipt_kind") == "public_egress_probe":
            yield value
        for child in value.values():
            yield from receipts(child)
    elif isinstance(value, list):
        for child in value:
            yield from receipts(child)
    elif isinstance(value, str):
        for line in value.splitlines():
            try:
                child = json.loads(line)
            except json.JSONDecodeError:
                # Ordinary job output is not a receipt. An identifiable probe
                # receipt with broken JSON is evidence of corruption, not lag.
                if re.search(r'"receipt_kind"\s*:\s*"public_egress_probe"', line):
                    raise SystemExit("malformed public egress probe receipt JSON")
                continue
            yield from receipts(child)


logs = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if not isinstance(logs, list):
    raise SystemExit("Cloud Logging readback must be a JSON list")
observed = list(receipts(logs))
if not observed:
    print("public egress probe receipt not yet visible for the exact execution", file=sys.stderr)
    raise SystemExit(3)
if len(observed) != 1:
    raise SystemExit(
        f"expected exactly one public egress probe receipt for the execution; found {len(observed)}"
    )
receipt = observed[0]
errors = validate_sources_off_probe_receipt(
    receipt,
    expected_candidate_sha=sys.argv[3],
    expected_manifest_digest=sys.argv[4],
    expected_egress=sys.argv[6],
)
if receipt.get("job") != sys.argv[5]:
    errors.append(
        f"sources-off egress probe receipt.job must be {sys.argv[5]!r}; got {receipt.get('job')!r}"
    )
if errors:
    raise SystemExit("invalid public egress probe receipt: " + "; ".join(errors))
Path(sys.argv[2]).write_text(
    json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY
  then
    return 0
  else
    receipt_status=$?
  fi
  if [ "${receipt_status}" -ne 3 ]; then
    echo "Error: public egress probe runtime receipt failed validation." >&2
    return 1
  fi
  if [ "${attempt}" -lt 6 ]; then
    echo "Waiting for the exact public egress probe receipt (attempt ${attempt}/6)..." >&2
    sleep 10
  fi
  done
  echo "Error: public egress probe receipt still absent after six reads; refusing deployment." >&2
  return 1
}

run_public_egress_probe() {
  local description actual_egress
  echo "Proving sources-off public egress is denied from the candidate worker job..."
  rm -f "${PUBLIC_EGRESS_PROBE_REPORT}"
  if ! description="$(gcloud run jobs describe "${WORKER_CANDIDATE_JOB}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format=json)"; then
    write_public_egress_probe_receipt "failed" "job_readback_failed" "" "not_run"
    return 1
  fi
  if ! actual_egress="$(printf '%s' "${description}" | cloud_run_job_vpc_egress)"; then
    write_public_egress_probe_receipt "failed" "job_readback_invalid" "" "not_run"
    return 1
  fi
  if [ "${actual_egress}" != "ALL_TRAFFIC" ]; then
    write_public_egress_probe_receipt \
      "failed" "vpc_egress_not_all_traffic" "${actual_egress}" "not_run"
    return 1
  fi
  if ! gcloud run jobs execute "${WORKER_CANDIDATE_JOB}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --args="product_ops/deployment/cloud_run_job_entrypoint.py,public-egress-probe" \
    --wait \
    --quiet; then
    write_public_egress_probe_receipt \
      "failed" "public_canary_reachable_or_execution_failed" \
      "${actual_egress}" "failed"
    return 1
  fi
  capture_public_egress_probe_receipt "${actual_egress}"
}

PROD_API_EXTRA_INVOKERS=()
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  project_number="$(gcloud projects describe "${GCP_PROJECT}" --format='value(projectNumber)')"
  if [[ ! "${project_number}" =~ ^[0-9]+$ ]]; then
    echo "Error: could not identify the production project's Cloud Monitoring service agent." >&2
    exit 1
  fi
  PROD_API_EXTRA_INVOKERS+=("serviceAccount:service-${project_number}@gcp-sa-monitoring-notification.iam.gserviceaccount.com")
  if [ -n "${ODP_PROD_API_INVOKER_GROUP:-}" ]; then
    PROD_API_EXTRA_INVOKERS+=("group:${ODP_PROD_API_INVOKER_GROUP}")
  fi
fi

#
echo "Recording the existing API/Web traffic before any runtime mutation..."
capture_service_traffic "${API_SERVICE}" "${API_TRAFFIC_SNAPSHOT}"
capture_service_traffic "${WEB_SERVICE}" "${WEB_TRAFFIC_SNAPSHOT}"
# Before any Cloud Run mutation: this attempt's revision name and tag must be
# new to both services (see release_revision_suffix / release_revision_tag).
assert_candidate_unused "${API_TRAFFIC_SNAPSHOT}" "${API_REVISION_TAG}" "${API_SERVICE}-${REVISION_SUFFIX}"
assert_candidate_unused "${WEB_TRAFFIC_SNAPSHOT}" "${WEB_REVISION_TAG}" "${WEB_SERVICE}-${REVISION_SUFFIX}"
capture_scheduler_trigger "${SCHEDULER_SCHEDULE_NAME}" "${SCHEDULER_TRIGGER_SNAPSHOT}" with-job-binding
capture_scheduler_trigger "${WORKER_SCHEDULE_NAME}" "${WORKER_TRIGGER_SNAPSHOT}" with-job-binding
# The API reads the data platform's publication store through a read-only
# Cloud Storage mount at ODAY_PUBLISHED_PRODUCTS_ROOT. The preflight has already
# refused a partial binding, so the bucket alone says whether one is configured.
# Cloud Run carries volumes over from the previous revision; clearing them first
# leaves exactly this mount after a changed path or bucket, and none once the
# binding is removed. The API uses no other volume (secrets arrive as env).
# metadata-cache-ttl-secs=0: Cloud Storage FUSE otherwise caches object metadata
# for 60 seconds, which would delay seeing a retracted publication.
API_PUBLISHED_PRODUCTS_ARGS=()
if [ -n "${ODAY_PUBLISHED_PRODUCTS_BUCKET:-}" ]; then
  API_PUBLISHED_PRODUCTS_ARGS=(
    --clear-volume-mounts
    --clear-volumes
    "--add-volume=name=published-products,type=cloud-storage,bucket=${ODAY_PUBLISHED_PRODUCTS_BUCKET},readonly=true,mount-options=metadata-cache-ttl-secs=0"
    "--add-volume-mount=volume=published-products,mount-path=${ODAY_PUBLISHED_PRODUCTS_ROOT}"
  )
elif grep -qF '"gcsfuse.run.googleapis.com"' "${API_TRAFFIC_SNAPSHOT}"; then
  API_PUBLISHED_PRODUCTS_ARGS=(--clear-volume-mounts --clear-volumes)
fi
OLD_API_URL="$(service_snapshot_url "${API_TRAFFIC_SNAPSHOT}")"
OLD_WEB_URL="$(service_snapshot_url "${WEB_TRAFFIC_SNAPSHOT}")"
ROLLBACK_ARMED=true

echo "Deploying immutable migration candidate Cloud Run Job..."
gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}" \
  --image="${WORKER_IMAGE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --service-account="${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
  --set-cloudsql-instances="${GCP_CLOUD_SQL_INSTANCE}" \
  --env-vars-file="${API_ENV_FILE}" \
  --set-secrets="${API_SECRET_BINDINGS}" \
  --command=python \
  --args="product_ops/deployment/cloud_run_job_entrypoint.py,migrate" \
  --tasks=1 \
  --max-retries=0 \
  --task-timeout=1800s \
  "${CLOUD_RUN_NETWORK_ARGS[@]}" \
  --labels="oday-release-sha=${ODAY_RELEASE_SHA},oday-runtime=migration,oday-data-binding=live" \
  --quiet

# This gate verifies both the exact migration receipt and backward
# compatibility with the old revisions that still carry all production
# traffic. No candidate service is deployed until this passes.
#
# The old revision has no minScale and receives no traffic between deploys, so
# this probe pays a Cloud Run cold start. The retry bounds below are explicit
# at the call site so the worst-case gate duration stays auditable: per probe
# at most ${MIGRATION_COMPAT_RETRY_ATTEMPTS} attempts of
# ${MIGRATION_COMPAT_TIMEOUT}s plus backoff, never past
# ${MIGRATION_COMPAT_RETRY_DEADLINE}s. Exhausting either bound still fails the
# gate closed, before any candidate traffic and with the rollback trap armed.
run_migration_compatibility_gate() {
  if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
    verify_database_target before-migration || return 1
  fi
  execute_job "migration" "${MIGRATION_CANDIDATE_JOB}"
  if [ -z "${OLD_API_URL}" ] && [ -z "${OLD_WEB_URL}" ]; then
    run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py bootstrap-compatibility \
      --environment "${ODP_DEPLOY_ENV}" \
      --release-sha "${ODAY_RELEASE_SHA}" \
      --output "${MIGRATION_COMPAT_REPORT}"
    return
  fi
  if [ -z "${OLD_API_URL}" ] || [ -z "${OLD_WEB_URL}" ]; then
    echo "Error: bootstrap state is inconsistent; API and Web must both exist or both be absent." >&2
    return 1
  fi
  # The old API is private too; its stable URL is the transport token audience.
  local correlation="corr-cloud-run-compat-${ODP_DEPLOY_ENV}-${ODAY_RELEASE_SHA}"
  local -a probes=(
    --api-url "${OLD_API_URL}"
    --web-url "${OLD_WEB_URL}"
    --timeout "${MIGRATION_COMPAT_TIMEOUT}"
    --compat-retry-attempts "${MIGRATION_COMPAT_RETRY_ATTEMPTS}"
    --compat-retry-backoff-seconds "${MIGRATION_COMPAT_RETRY_BACKOFF}"
    --compat-retry-max-backoff-seconds "${MIGRATION_COMPAT_RETRY_MAX_BACKOFF}"
    --compat-retry-deadline-seconds "${MIGRATION_COMPAT_RETRY_DEADLINE}"
  )
  if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
    grant_api_service_invokers "${API_SERVICE}"
    run_private_release_smoke compatibility-smoke "${MIGRATION_COMPAT_REPORT}" \
      "${OLD_API_URL}" "" "" "${correlation}" "${probes[@]}"
  else
    prepare_private_api_transport "${API_SERVICE}" "${OLD_API_URL}" || return 1
    run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py compatibility-smoke \
      "${probes[@]}" --correlation-id "${correlation}" --output "${MIGRATION_COMPAT_REPORT}"
  fi
}

# The old scheduler and worker must not touch the database while it migrates.
# Both snapshots are recorded and ROLLBACK_ARMED is set, so from here any
# failure restores each trigger to its recorded target and state (a trigger
# that was PAUSED stays PAUSED). The triggers then stay paused until this
# release passes its live gate.
#
# Wait bound: an execution ends after at most task-timeout x (1 + max-retries).
# The worker job this script deploys sets the longer one, 900s x 4 = 3600s (the
# scheduler's is 600s x 1), plus 300s for container starts between attempts.
# Past the bound the release fails before the migration job runs.
OLD_EXECUTION_WAIT_SECONDS=3900
OLD_EXECUTION_POLL_SECONDS=30
echo "Pausing the scheduler and worker triggers before the migration..."
arm_scheduler_recovery "${SCHEDULER_TRIGGER_SNAPSHOT}" "${WORKER_TRIGGER_SNAPSHOT}"
SCHEDULER_ROLLBACK_ARMED=true
pause_scheduler_trigger "${SCHEDULER_SCHEDULE_NAME}"
pause_scheduler_trigger "${WORKER_SCHEDULE_NAME}"
wait_for_trigger_jobs_idle "${OLD_EXECUTION_WAIT_SECONDS}" "${OLD_EXECUTION_POLL_SECONDS}" \
  "${SCHEDULER_SCHEDULE_NAME}" "${SCHEDULER_TRIGGER_SNAPSHOT}" \
  "${WORKER_SCHEDULE_NAME}" "${WORKER_TRIGGER_SNAPSHOT}"
# From here until the gate passes, a restore must first prove that the migration
# execution has ended.
record_release_recovery migration-job "${MIGRATION_CANDIDATE_JOB}"
UNFINISHED_MIGRATION_JOB="${MIGRATION_CANDIDATE_JOB}"
run_migration_compatibility_gate
UNFINISHED_MIGRATION_JOB=""
record_release_recovery migration-job ""
capture_acceptance_prerequisite_counts || echo "Acceptance prerequisite counts: unknown (readback failed)." >&2

echo "Deploying immutable API candidate without production traffic..."
# A first release creates the service, and Cloud Run rejects the no-traffic flag
# on create: the first revision always takes 100% of a new service. Existing
# services keep the no-traffic blue/green path unchanged.
if ! API_SERVICE_PRESENCE="$(cloud_run_service_presence "${API_SERVICE}")"; then
  exit 1
fi
API_TRAFFIC_ARGS=()
if [ "${API_SERVICE_PRESENCE}" = "present" ]; then
  API_TRAFFIC_ARGS=(--no-traffic)
fi
# The dev API ran out of memory at Cloud Run's 512Mi default (OOM and 504s on
# 2026-12-21) and was raised to 1Gi by hand; record it so a release keeps it.
# Other environments send no memory setting: an existing service keeps its own
# and a new one gets the Cloud Run default.
API_MEMORY_ARGS=()
if [ "${ODP_DEPLOY_ENV}" = "dev" ]; then
  API_MEMORY_ARGS=(--memory=1Gi)
fi
gcloud run deploy "${API_SERVICE}" \
  --image="${API_IMAGE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --platform=managed \
  --port=8000 \
  --service-account="${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
  --add-cloudsql-instances="${GCP_CLOUD_SQL_INSTANCE}" \
  --env-vars-file="${API_ENV_FILE}" \
  --set-secrets="${API_SERVICE_SECRET_BINDINGS}" \
  "${API_PUBLISHED_PRODUCTS_ARGS[@]}" \
  "${PROD_API_AUDIENCE_ARGS[@]}" \
  --labels="oday-release-sha=${ODAY_RELEASE_SHA},oday-data-binding=live" \
  --revision-suffix="${REVISION_SUFFIX}" \
  "${CLOUD_RUN_NETWORK_ARGS[@]}" \
  "${PROD_INGRESS_ARGS[@]}" \
  --tag="${API_REVISION_TAG}" \
  "${API_MEMORY_ARGS[@]}" \
  "${API_TRAFFIC_ARGS[@]}" \
  --no-allow-unauthenticated \
  --quiet

gcloud run services describe "${API_SERVICE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --format=json >"${API_CANDIDATE_DESCRIPTION}"
API_REVISION="$(tagged_revision "${API_CANDIDATE_DESCRIPTION}" "${API_REVISION_TAG}")"
API_URL="$(tagged_revision_url "${API_CANDIDATE_DESCRIPTION}" "${API_REVISION_TAG}")"
API_SERVICE_AUDIENCE="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"
# A first release has just created the API service, so this is the first point
# its service-scoped invokers can be bound; on an existing service the bindings
# are already present and the grant is a no-op. The Web BFF runtime identity
# needs it before the Web candidate serves.
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  grant_api_service_invokers "${API_SERVICE}" "${PROD_API_EXTRA_INVOKERS[@]}"
else
  prepare_private_api_transport "${API_SERVICE}" "${API_SERVICE_AUDIENCE}" "${PROD_API_EXTRA_INVOKERS[@]}"
fi
# Hold what Cloud Run recorded to the binding requested, before the candidate is
# used for anything: read-only, the configured bucket, mounted where the API reads.
run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py published-products-binding \
  --service-description="${API_CANDIDATE_DESCRIPTION}"

echo "Deploying immutable scheduler candidate Cloud Run Job..."
gcloud run jobs deploy "${SCHEDULER_CANDIDATE_JOB}" \
  --image="${SCHEDULER_IMAGE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --service-account="${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
  --set-cloudsql-instances="${GCP_CLOUD_SQL_INSTANCE}" \
  --env-vars-file="${API_ENV_FILE}" \
  --set-secrets="${API_SECRET_BINDINGS}" \
  --command=python \
  --args="product_ops/deployment/cloud_run_job_entrypoint.py,scheduler" \
  --tasks=1 \
  --max-retries=0 \
  --task-timeout=600s \
  "${CLOUD_RUN_NETWORK_ARGS[@]}" \
  --labels="oday-release-sha=${ODAY_RELEASE_SHA},oday-runtime=scheduler,oday-data-binding=live" \
  --quiet

echo "Deploying immutable worker candidate Cloud Run Job..."
gcloud run jobs deploy "${WORKER_CANDIDATE_JOB}" \
  --image="${WORKER_IMAGE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --service-account="${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
  --set-cloudsql-instances="${GCP_CLOUD_SQL_INSTANCE}" \
  --env-vars-file="${API_ENV_FILE}" \
  --set-secrets="${API_SECRET_BINDINGS}" \
  --command=python \
  --args="product_ops/deployment/cloud_run_job_entrypoint.py,worker,--max-jobs,100" \
  --tasks=1 \
  --max-retries=3 \
  --task-timeout=900s \
  "${CLOUD_RUN_NETWORK_ARGS[@]}" \
  --labels="oday-release-sha=${ODAY_RELEASE_SHA},oday-runtime=worker,oday-data-binding=live" \
  --quiet

for job in "${SCHEDULER_CANDIDATE_JOB}" "${WORKER_CANDIDATE_JOB}"; do
  gcloud run jobs add-iam-policy-binding "${job}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --member="serviceAccount:${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT}" \
    --role="roles/run.invoker" \
    --quiet
done

if [ "${ODP_EXTERNAL_PROVIDER_MODE:-}" = "disabled" ]; then
  run_public_egress_probe
fi

# The scheduler must persist an enqueue receipt. The worker must either leave a
# terminal success receipt or prove that the durable queue is drained; a
# same-minute scheduler idempotency replay may legitimately leave no new work.
# Wrapper exit codes make retry-queued work retryable by Cloud Run and make
# FAILED/CANCELLED/DLQ non-zero.
execute_job "scheduler" "${SCHEDULER_CANDIDATE_JOB}"
execute_job "worker" "${WORKER_CANDIDATE_JOB}" \
  --args="product_ops/deployment/cloud_run_job_entrypoint.py,worker,--max-jobs,1"

# This deterministic serializer imports only Python's standard library.
python3 - "${WEB_ENV_FILE}" "${API_URL}" "${API_SERVICE_AUDIENCE}" <<'PY'
import json
import os
import sys

payload = {
    "NODE_ENV": "production",
    "ODAY_ENV": os.environ["ODP_DEPLOY_ENV"],
    "ODP_DEPLOY_ENV": os.environ["ODP_DEPLOY_ENV"],
    "ODAY_RELEASE_SHA": os.environ["ODAY_RELEASE_SHA"],
    # Normalised to full|dev-admin|core-ops at the top of this script; the default only
    # matters when this serializer is exercised on its own.
    "ODP_RELEASE_PROFILE": os.environ.get("ODP_RELEASE_PROFILE", "full"),
    # Same admitted MANIFEST_DIGEST export as the API; never infer Web identity
    # from an API response. Missing metadata stays empty and fails strict readback.
    "ODP_RELEASE_MANIFEST_DIGEST": os.environ.get("ODP_RELEASE_MANIFEST_DIGEST", ""),
    "ODP_REQUIRE_LIVE_DATA": os.environ["ODP_REQUIRE_LIVE_DATA"],
    "ODP_DATA_BINDING_MODE": os.environ["ODP_DATA_BINDING_MODE"],
    "ODP_PRODUCT_MODE": os.environ["ODP_PRODUCT_MODE"],
    "NEXT_PUBLIC_ODP_PRODUCT_MODE": os.environ["ODP_PRODUCT_MODE"],
    "NEXT_PUBLIC_ODP_DATA_BINDING_MODE": os.environ["ODP_DATA_BINDING_MODE"],
    "NEXT_PUBLIC_ODAY_RELEASE_SHA": os.environ["ODAY_RELEASE_SHA"],
    "ODP_API_BASE_URL": sys.argv[2],
    "ODP_API_SERVICE_AUDIENCE": sys.argv[3],
    "NEXT_PUBLIC_ODP_API_BASE_URL": sys.argv[2],
    # The canonical web origin backs cookies, CSRF, and redirects in every auth
    # mode; the Web runtime fails closed without it in production, so it is not
    # part of the OIDC-only block below. The preflight has already proven it is
    # set, which is why this is a direct lookup.
    "ODP_WEB_BASE_URL": os.environ["ODP_WEB_BASE_URL"],
    "ODP_AUTH_MODE": os.environ["ODP_AUTH_MODE"],
    "ODP_AUTH_OIDC_ENABLED": os.environ["ODP_AUTH_OIDC_ENABLED"],
    # These values are part of the Web-to-API local JWT contract. The API
    # resolver uses the same defaults when the optional env vars are absent,
    # but writing them explicitly keeps both runtime manifests auditable.
    "ODP_AUTH_LOCAL_ISSUER": os.environ.get(
        "ODP_AUTH_LOCAL_ISSUER", "urn:odp:identity:local"
    ),
    # Application JWT audiences must match the API manifest above, not the
    # Cloud Run invoker audience. status.url can use a different hostname from
    # the configured JWT audience even when both URLs address the same service.
    "ODP_AUTH_LOCAL_AUDIENCES": os.environ.get(
        "ODP_AUTH_LOCAL_AUDIENCES", os.environ.get("ODP_AUTH_AUDIENCES", "")
    ),
    "ODP_AUTH_AUDIENCES": os.environ.get("ODP_AUTH_AUDIENCES", ""),
}
# resolve_auth_mode owns the decision; this stage only follows it, so the Web
# runtime can never disagree with the secrets bound to the same revision.
if payload["ODP_AUTH_OIDC_ENABLED"] == "true":
    payload["ODP_WEB_OIDC_ISSUER"] = os.environ["ODP_WEB_OIDC_ISSUER"]
    payload["ODP_WEB_OIDC_CLIENT_ID"] = os.environ["ODP_WEB_OIDC_CLIENT_ID"]
    payload["ODP_WEB_OIDC_ALLOWED_ALGS"] = "RS256"
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"), sort_keys=True)
PY

build_publish_sign "Web" WEB_IMAGE "infra/docker/web.Dockerfile" \
  --build-arg "ODP_API_BASE_URL=${API_URL}" \
  --build-arg "ODAY_RELEASE_SHA=${ODAY_RELEASE_SHA}" \
  --build-arg "ODP_REQUIRE_LIVE_DATA=${ODP_REQUIRE_LIVE_DATA}" \
  --build-arg "ODP_DATA_BINDING_MODE=${ODP_DATA_BINDING_MODE}" \
  --build-arg "ODP_PRODUCT_MODE=${ODP_PRODUCT_MODE}" \
  --build-arg "NEXT_PUBLIC_ODP_MAP_TILE_URL=${NEXT_PUBLIC_ODP_MAP_TILE_URL:-}" \
  --build-arg "NEXT_PUBLIC_ODP_GEOCODER_URL=${NEXT_PUBLIC_ODP_GEOCODER_URL:-}" \
  --build-arg "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION=${NEXT_PUBLIC_ODP_MAP_ATTRIBUTION:-}" \
  --build-arg "NEXT_PUBLIC_ODP_MAP_TERMS_URL=${NEXT_PUBLIC_ODP_MAP_TERMS_URL:-}"

echo "Deploying immutable Web candidate without production traffic..."
# A first release creates the service, and Cloud Run rejects the no-traffic flag
# on create: the first revision always takes 100% of a new service. Existing
# services keep the no-traffic blue/green path unchanged.
if ! WEB_SERVICE_PRESENCE="$(cloud_run_service_presence "${WEB_SERVICE}")"; then
  exit 1
fi
# Because a new Web service serves its first revision at once, it is created
# private and only opened to allUsers at promotion (see grant_service_invoker).
WEB_TRAFFIC_ARGS=()
WEB_ACCESS_ARGS=(--no-allow-unauthenticated)
if [ "${WEB_SERVICE_PRESENCE}" = "present" ]; then
  WEB_TRAFFIC_ARGS=(--no-traffic)
  WEB_ACCESS_ARGS=(--allow-unauthenticated)
fi
gcloud run deploy "${WEB_SERVICE}" \
  --image="${WEB_IMAGE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --platform=managed \
  --port=3000 \
  --service-account="${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
  --add-cloudsql-instances="${GCP_CLOUD_SQL_INSTANCE}" \
  --env-vars-file="${WEB_ENV_FILE}" \
  --set-secrets="${WEB_SECRET_BINDINGS}" \
  --labels="oday-release-sha=${ODAY_RELEASE_SHA},oday-data-binding=live" \
  --revision-suffix="${REVISION_SUFFIX}" \
  "${CLOUD_RUN_NETWORK_ARGS[@]}" \
  "${PROD_INGRESS_ARGS[@]}" \
  --tag="${WEB_REVISION_TAG}" \
  "${WEB_TRAFFIC_ARGS[@]}" \
  "${WEB_ACCESS_ARGS[@]}" \
  --quiet

gcloud run services describe "${WEB_SERVICE}" \
  --region="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --format=json >"${WEB_CANDIDATE_DESCRIPTION}"
WEB_REVISION="$(tagged_revision "${WEB_CANDIDATE_DESCRIPTION}" "${WEB_REVISION_TAG}")"
WEB_URL="$(tagged_revision_url "${WEB_CANDIDATE_DESCRIPTION}" "${WEB_REVISION_TAG}")"

WEB_CANDIDATE_AUDIENCE=""
if [ "${WEB_SERVICE_PRESENCE}" = "absent" ]; then
  echo "First-release Web candidate is private; granting the smoke identity invoker access..."
  WEB_CANDIDATE_AUDIENCE="$(service_snapshot_url "${WEB_CANDIDATE_DESCRIPTION}")"
  if [[ -z "${WEB_CANDIDATE_AUDIENCE}" ]]; then
    echo "Error: first-release Web candidate has no service URL to use as token audience." >&2
    exit 1
  fi
  grant_service_invoker "${WEB_SERVICE}" "serviceAccount:${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}"
  if [ "${ODP_DEPLOY_ENV}" != "production" ]; then
    ODP_WEB_CANDIDATE_INVOKER_TOKEN="$(gcloud auth print-identity-token \
      --impersonate-service-account="${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}" \
      --audiences="${WEB_CANDIDATE_AUDIENCE}")"
    if [[ -z "${ODP_WEB_CANDIDATE_INVOKER_TOKEN}" ]]; then
      echo "Error: failed to mint the first-release Web candidate invoker token." >&2
      exit 1
    fi
    if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
      echo "::add-mask::${ODP_WEB_CANDIDATE_INVOKER_TOKEN}"
    fi
    export ODP_WEB_CANDIDATE_INVOKER_TOKEN
    wait_for_private_candidate_invoker "${WEB_URL}" "${ODP_WEB_CANDIDATE_INVOKER_TOKEN}"
  fi
fi

if [[ -z "${ODP_OPERATOR_SMOKE_BEARER_TOKEN:-}" ]]; then
  smoke_audience="${ODP_AUTH_AUDIENCES%%,*}"
  if [[ -z "${smoke_audience//[[:space:]]/}" ]]; then
    echo "Error: ODP_AUTH_AUDIENCES must provide a smoke token audience." >&2
    exit 1
  fi
  ODP_OPERATOR_SMOKE_BEARER_TOKEN="$(gcloud auth print-identity-token \
    --impersonate-service-account="${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}" \
    --audiences="${smoke_audience}" \
    --include-email)"
  if [[ -z "${ODP_OPERATOR_SMOKE_BEARER_TOKEN}" ]]; then
    echo "Error: failed to mint short-lived smoke identity token." >&2
    exit 1
  fi
  export ODP_OPERATOR_SMOKE_BEARER_TOKEN
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    echo "::add-mask::${ODP_OPERATOR_SMOKE_BEARER_TOKEN}"
  fi
fi

echo "Running release-aware smoke checks against tagged candidate revisions..."
# A tagged candidate has no warm instance, so allow for the measured cold start.
candidate_correlation="corr-cloud-run-${ODP_DEPLOY_ENV}-${ODAY_RELEASE_SHA}"
candidate_probes=(
  --api-url "${API_URL}"
  --web-url "${WEB_URL}"
  --expected-sha "${ODAY_RELEASE_SHA}"
  --timeout "${CANDIDATE_SMOKE_TIMEOUT_SECONDS:-60}"
)
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  run_private_release_smoke smoke "${SMOKE_REPORT}" "${API_SERVICE_AUDIENCE}" "${WEB_CANDIDATE_AUDIENCE}" \
    "${API_ENV_FILE}" "${candidate_correlation}" "${candidate_probes[@]}"
else
  mint_api_invoker_token "${API_SERVICE_AUDIENCE}"
  run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py smoke \
    --runtime-env-file "${API_ENV_FILE}" "${candidate_probes[@]}" \
    --correlation-id "${candidate_correlation}" --output "${SMOKE_REPORT}"
fi

if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  verify_database_target before-traffic-switch
fi
upsert_scheduler_trigger \
  "${SCHEDULER_SCHEDULE_NAME}" \
  "${SCHEDULER_CANDIDATE_JOB}" \
  "${SCHEDULER_IMAGE}" "${ODP_SCHEDULER_CRON}" \
  "${ODP_SCHEDULER_TIME_ZONE}" "${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT}" \
  "${SCHEDULER_TRIGGER_SNAPSHOT}" "${ODAY_RELEASE_SHA}"
upsert_scheduler_trigger \
  "${WORKER_SCHEDULE_NAME}" \
  "${WORKER_CANDIDATE_JOB}" \
  "${WORKER_IMAGE}" "${ODP_WORKER_CRON}" \
  "${ODP_SCHEDULER_TIME_ZONE}" "${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT}" \
  "${WORKER_TRIGGER_SNAPSHOT}" "${ODAY_RELEASE_SHA}"
promote_service_traffic "${API_SERVICE}" "${API_REVISION}"
if [ "${WEB_SERVICE_PRESENCE}" = "absent" ]; then
  echo "Promotion: opening the first-release Web service to public invocation..."
  grant_service_invoker "${WEB_SERVICE}" "allUsers"
fi
promote_service_traffic "${WEB_SERVICE}" "${WEB_REVISION}"

if [ -n "${CLOUD_RUN_MIN_INSTANCES:-}" ]; then
  for min_service in "${API_SERVICE}" "${WEB_SERVICE}"; do
    echo "Keeping ${CLOUD_RUN_MIN_INSTANCES} warm instance(s) for ${min_service} (service-level minimum)..."
    gcloud run services update "${min_service}" \
      --min="${CLOUD_RUN_MIN_INSTANCES}" \
      --region="${GCP_REGION}" \
      --project="${GCP_PROJECT}" \
      --quiet
  done
fi

# ODP-LIVE-E2E-001: the release is serving but is not committed yet. The live
# E2E gate drives the promoted release the way an operator would -- authenticate,
# read the operator bootstrap, enqueue durable work, watch the worker take it to
# a terminal state, read the durable audit receipt back -- and rejects any
# fixture/mock surrogate or missing MLflow production alias. Because this runs
# before DEPLOYMENT_COMMITTED, a failure falls through the EXIT trap and rolls
# traffic and the scheduler triggers back to the previous release.
echo "Running fail-closed live E2E acceptance gate against the promoted release..."
# Resolve the served origins into variables first. Inside the argv of the gate
# invocation a failing command substitution would expand to an empty string
# without tripping `set -e`, handing the gate a blank URL. Dev deliberately
# uses the Cloud Run default service URL; production uses the configured HTTPS
# custom domains so the final gate exercises the public production contract.
if [ "${ODP_DEPLOY_ENV}" = "production" ]; then
  LIVE_E2E_API_URL="${ODP_PROD_API_URL}"
  LIVE_E2E_WEB_URL="${ODP_PROD_DEPLOY_URL}"
else
  LIVE_E2E_API_URL="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"
  # The Web CSRF boundary trusts ODP_WEB_BASE_URL (and the container's own
  # origin), not every alias Cloud Run serves the same service under, so the
  # password journey must run against the canonical origin users sign in at.
  LIVE_E2E_WEB_URL="${ODP_WEB_BASE_URL:-$(service_snapshot_url "${WEB_CANDIDATE_DESCRIPTION}")}"
fi
if [[ -z "${LIVE_E2E_API_URL}" || -z "${LIVE_E2E_WEB_URL}" ]]; then
  echo "Live E2E gate cannot run: served origin lookup returned empty" \
    "(api='${LIVE_E2E_API_URL}' web='${LIVE_E2E_WEB_URL}')." >&2
  exit 1
fi
if [ "${WEB_SERVICE_PRESENCE}" = "absent" ]; then
  echo "Waiting for public invocation to become effective on ${LIVE_E2E_WEB_URL}..."
  wait_for_public_service_invoker "${LIVE_E2E_WEB_URL}"
fi
# `deploymentMode` is what the *runtime* reports back from
# `apps/api/oday_api/runtime_mode.deployment_mode()`, which reads the
# ODP_DEPLOY_ENV/ODAY_ENV/ODP_ENV triple this script writes into the API env
# payload above. So the expectation must be derived from that same value, not
# from a hardcoded "production": a dev deploy legitimately reports
# `deploymentMode=dev` while still being a live, production-mode runtime
# (ODP_PRODUCT_MODE/ODP_REQUIRE_LIVE_DATA carry that, and the gate asserts them
# separately). Hardcoding "production" made every dev deploy promote and then
# roll straight back. The var override stays for environments whose runtime env
# name differs from the deploy env name.
LIVE_E2E_DEPLOYMENT_MODE="${ODP_LIVE_E2E_DEPLOYMENT_MODE:-${ODP_DEPLOY_ENV}}"
if [[ -z "${LIVE_E2E_DEPLOYMENT_MODE}" ]]; then
  echo "Live E2E gate cannot run: neither ODP_LIVE_E2E_DEPLOYMENT_MODE nor" \
    "ODP_DEPLOY_ENV is set, so the expected deploymentMode is unknown." >&2
  exit 1
fi
# Production reaches the API through its custom domain, but the transport
# audience stays the API's stable Cloud Run service URL.
mint_api_invoker_token "${API_SERVICE_AUDIENCE}"
if [ -n "${ODP_DEV_SMOKE_FOREGROUND_FD:-}" ]; then
  # No command/plugin/receipt path: the parent owns the actual lifecycle and
  # canonical same-process gate. Only minted service tokens cross this socket;
  # admin/new-account/GitHub credentials never enter this shell or a file.
  export LIVE_E2E_API_URL LIVE_E2E_WEB_URL LIVE_E2E_DEPLOYMENT_MODE WORKER_CANDIDATE_JOB
  # This socket acknowledgement imports only Python's standard library.
  python3 - <<'PY'
import json, os, socket, sys
try:
    channel = socket.socket(fileno=int(os.environ["ODP_DEV_SMOKE_FOREGROUND_FD"]))
    channel.settimeout(1800)
    names = ("ODAY_RELEASE_SHA", "MANIFEST_DIGEST", "ODP_DEPLOY_ENV", "ODP_RELEASE_PROFILE",
             "ODP_EXTERNAL_PROVIDER_MODE", "LIVE_E2E_API_URL", "LIVE_E2E_WEB_URL",
             "LIVE_E2E_DEPLOYMENT_MODE", "WORKER_CANDIDATE_JOB", "GCP_REGION", "GCP_PROJECT",
             "ODP_OPERATOR_SMOKE_BEARER_TOKEN", "ODP_API_INVOKER_TOKEN")
    payload = {name: os.environ.get(name, "") for name in names}
    channel.sendall(json.dumps(payload).encode() + b"\n")
    # Fixed acknowledgement, not an uploaded passing receipt or a gate override.
    reply = channel.recv(16)
    if reply != b"PASS\n":
        raise ValueError
except Exception:
    sys.exit("Error: PROVISIONING_FOREGROUND_GATE_REFUSED")
PY
else
FULL_ACCEPTANCE_ARGS=()
if [ "${ODP_RELEASE_PROFILE:-full}" = "full" ]; then
  FULL_ACCEPTANCE_ARGS=(--require-full-acceptance)
fi
run_locked_python delivery_toolchain/e2e/check_live_e2e_gate.py \
  --api-url "${LIVE_E2E_API_URL}" \
  --web-url "${LIVE_E2E_WEB_URL}" \
  --expected-sha "${ODAY_RELEASE_SHA}" \
  --expected-deployment "${LIVE_E2E_DEPLOYMENT_MODE}" \
  --worker-job "${WORKER_CANDIDATE_JOB}" \
  --gcp-region "${GCP_REGION}" \
  --gcp-project "${GCP_PROJECT}" \
  --worker-deadline-seconds "${ODP_LIVE_E2E_WORKER_DEADLINE_SECONDS:-600}" \
  --release-profile "${ODP_RELEASE_PROFILE:-full}" \
  "${FULL_ACCEPTANCE_ARGS[@]}" \
  --output "${LIVE_E2E_REPORT}"
fi

# Both one-shot reports and the promoted live gate have passed. Prior PAUSED
# triggers remain PAUSED. A new trigger stays PAUSED unless explicitly enabled.
for resume_mode in verify-only resume; do
  resume_scheduler_trigger "${SCHEDULER_SCHEDULE_NAME}" "${SCHEDULER_CANDIDATE_JOB}" \
    "${SCHEDULER_IMAGE}" "${ODP_SCHEDULER_CRON}" "${ODP_SCHEDULER_TIME_ZONE}" \
    "${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT}" "${SCHEDULER_TRIGGER_SNAPSHOT}" \
    "${ODAY_RELEASE_SHA}" scheduler "${JOB_REPORT_DIR}/scheduler-validation.json" "${ODP_NEW_SCHEDULER_STATE:-PAUSED}" "${resume_mode}"
  resume_scheduler_trigger "${WORKER_SCHEDULE_NAME}" "${WORKER_CANDIDATE_JOB}" \
    "${WORKER_IMAGE}" "${ODP_WORKER_CRON}" "${ODP_SCHEDULER_TIME_ZONE}" \
    "${ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT}" "${WORKER_TRIGGER_SNAPSHOT}" \
    "${ODAY_RELEASE_SHA}" worker "${JOB_REPORT_DIR}/worker-validation.json" "${ODP_NEW_SCHEDULER_STATE:-PAUSED}" "${resume_mode}"
done
# The commit point. Signals are ignored from here, and the record is written
# first, so neither the EXIT handler nor the closing step undoes this release.
trap '' INT TERM
record_release_recovery phase committed
DEPLOYMENT_COMMITTED=true

echo "=== Cloud Run deployment passed all live-data gates ==="
echo "API Endpoint: ${LIVE_E2E_API_URL}"
echo "Web Endpoint: ${LIVE_E2E_WEB_URL}"
echo "Migration Job: ${MIGRATION_CANDIDATE_JOB}"
echo "Worker Job: ${WORKER_CANDIDATE_JOB} (${WORKER_SCHEDULE_NAME})"
echo "Scheduler Job: ${SCHEDULER_CANDIDATE_JOB} (${SCHEDULER_SCHEDULE_NAME})"
