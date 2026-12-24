#!/usr/bin/env bash
#
# Cloud Run traffic helpers for deploy_cloud_run_waji.sh. This file only
# defines functions so rollback behavior can be exercised independently.

ODP_TRAFFIC_HELPER="${ODP_TRAFFIC_HELPER:-product_ops/deployment/cloud_run_traffic.py}"
ODP_SCHEDULER_HELPER="${ODP_SCHEDULER_HELPER:-product_ops/deployment/cloud_scheduler_trigger.py}"
ODP_JOB_VALIDATOR="${ODP_JOB_VALIDATOR:-product_ops/deployment/validate_cloud_run_live_deployment.py}"

# Exit codes for resolve_image_digest:
#   0: image digest resolved (stdout holds "<repo>@sha256:<64-hex>").
#   3: Artifact Registry explicitly reported that the image tag does not exist.
#   1: lookup failed (billing, permission, auth, network, missing repo,
#      malformed output, or unrecognized error); stderr reports image + category
#      without echoing raw gcloud output or credentials.
resolve_image_digest() {
  local image="${1:-}" raw_output="" digest="" stderr_file="" stderr_text=""
  local gcloud_status=0 category="unrecognized_lookup_error"
  local found_not_found=0 other_error=0 line=""
  if [[ -z "${image}" ]]; then
    echo "Error: Artifact Registry lookup failed for '<empty>' (category=invalid_image_reference)." >&2
    return 1
  fi
  if [[ "${image}" =~ ^[^[:space:]]+@sha256:[0-9a-f]{64}$ ]]; then
    printf '%s' "${image}"
    return 0
  fi
  stderr_file="$(mktemp)" || {
    echo "Error: Artifact Registry lookup failed for '${image}' (category=local_runtime_error)." >&2
    return 1
  }
  if raw_output="$(gcloud artifacts docker images describe "${image}" \
    --format='value(image_summary.digest)' 2>"${stderr_file}")"; then
    rm -f "${stderr_file}"
    digest="${raw_output%$'\r'}"
    if [[ ! "${digest}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "Error: Artifact Registry lookup failed for '${image}' (category=malformed_output): expected a single sha256 digest." >&2
      return 1
    fi
    printf '%s@%s' "${image%:*}" "${digest}"
    return 0
  else
    gcloud_status=$?
  fi
  stderr_text="$(tr -d '\r' < "${stderr_file}" 2>/dev/null || true)"
  rm -f "${stderr_file}"

  while IFS= read -r line; do
    if [[ "${line}" == "ERROR: (gcloud.artifacts.docker.images.describe) Image not found." ]]; then
      found_not_found=1
    elif [[ "${line}" == ERROR:* ]]; then
      other_error=1
    fi
  done <<< "${stderr_text}"

  if [[ -z "${raw_output}" && "${found_not_found}" -eq 1 && "${other_error}" -eq 0 ]]; then
    return 3
  fi

  if grep -qiE 'BILLING_DISABLED|billing to be enabled|billing account.*(disabled|not active|closed|delinquent)|requires billing|accountDisabled|billingNotEnabled' <<< "${stderr_text}"; then
    category="billing_disabled"
  elif grep -qiE "PERMISSION_DENIED|does not have permission|Permission '.*' denied|HTTP 403|403 Forbidden|\bforbidden\b" <<< "${stderr_text}"; then
    category="permission_denied"
  elif grep -qiE 'Repository .* not found|repositories/.* was not found' <<< "${stderr_text}"; then
    category="repository_not_found"
  elif grep -qiE 'Invalid Docker image|Invalid repository type|Invalid Docker string' <<< "${stderr_text}"; then
    category="invalid_image_reference"
  elif grep -qiE 'network (is unreachable|unreachable|error|timeout|timed out)|unreachable network|timed out|timeout|connection (refused|reset|aborted|closed|error)|could not reach|failed to connect|failed to resolve|failed to establish a new connection|name or service not known|temporary failure in name resolution|nodename nor servname|gaierror|Unable to find the server|TransportError|NewConnectionError|MaxRetryError|Max retries exceeded|ConnectionError|SSLError|EOF occurred in violation of protocol|UNAVAILABLE|DEADLINE_EXCEEDED|502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout' <<< "${stderr_text}"; then
    category="network_error"
  elif grep -qE '\bUNAUTHENTICATED\b' <<< "${stderr_text}" \
    || grep -qiE 'Reauthentication|reauthenticating|invalid_grant|invalid_token|unauthorized_client|invalid authentication credentials|InvalidCredentialsException|Could not automatically determine credentials|does not have any valid credentials|You do not currently have an active account selected|There was a problem refreshing (your current auth tokens|auth tokens for account)|HTTP 401|401 Unauthorized|RefreshError' <<< "${stderr_text}"; then
    category="authentication_failed"
  fi

  echo "Error: Artifact Registry lookup failed for '${image}' (category=${category}, exit=${gcloud_status})." >&2
  return 1
}

capture_service_traffic() {
  local service="$1"
  local output="$2"
  local existing
  existing="$(gcloud run services list \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --filter="metadata.name=${service}" \
    --format='value(metadata.name)')" || return 1
  if [ -z "${existing}" ]; then
    python3 "${ODP_TRAFFIC_HELPER}" write-absent \
      --description="${output}" \
      --service="${service}"
    return
  fi
  if [ "${existing}" != "${service}" ]; then
    echo "Error: Cloud Run service lookup for '${service}' was ambiguous: ${existing}" >&2
    return 1
  fi
  gcloud run services describe "${service}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format=json >"${output}"
  python3 "${ODP_TRAFFIC_HELPER}" restore-arg --description="${output}" >/dev/null || return 1
  python3 "${ODP_TRAFFIC_HELPER}" service-url --description="${output}" >/dev/null
}

# ODP-DEPLOY-FIRST-RELEASE-NO-TRAFFIC-FIX-001: `gcloud run deploy --no-traffic`
# is rejected when it would create the service, so the candidate deploy has to
# know whether the service exists right now. That is read from `gcloud run
# services describe` at deploy time -- not from the pre-release snapshot or the
# recovery mode an operator expected. Prints `present` or `absent`; only the
# explicit not-found answer means absent. Any other describe failure
# (permission, API, network) returns non-zero so the release fails closed
# rather than creating a service over one it could not read.
cloud_run_service_presence() {
  local service="$1"
  local stderr_file name
  stderr_file="$(mktemp)"
  if name="$(gcloud run services describe "${service}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --format='value(metadata.name)' 2>"${stderr_file}")"; then
    rm -f "${stderr_file}"
    if [ "${name}" != "${service}" ]; then
      echo "Error: Cloud Run describe for '${service}' returned '${name}'; presence is unknown." >&2
      return 1
    fi
    printf 'present'
    return 0
  fi
  if grep -qF "Cannot find service [${service}]" "${stderr_file}"; then
    rm -f "${stderr_file}"
    printf 'absent'
    return 0
  fi
  cat "${stderr_file}" >&2
  rm -f "${stderr_file}"
  echo "Error: cannot determine whether Cloud Run service '${service}' exists; refusing to deploy." >&2
  return 1
}

# A first release cannot hide its Web candidate behind --no-traffic: the first
# revision of a new service takes 100% of it. So a new Web service is created
# without public invocation, the smoke reaches it through Cloud Run IAM with a
# short-lived identity token sent as X-Serverless-Authorization (the
# application still sees an anonymous browser request), and allUsers is only
# granted at promotion. A failed verification deletes the service before that.
grant_service_invoker() {
  local service="$1"
  local member="$2"
  gcloud run services add-iam-policy-binding "${service}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --member="${member}" \
    --role="roles/run.invoker" \
    --quiet >/dev/null
}

# Proves the candidate refuses anonymous callers, then waits (bounded) for the
# fresh invoker binding to admit the smoke identity. IAM bindings propagate
# asynchronously, so without this the smoke can fail on a 403 that is only
# propagation lag.
wait_for_private_candidate_invoker() {
  local url="$1"
  local token="$2"
  local attempts="${ODP_CANDIDATE_INVOKER_WAIT_ATTEMPTS:-24}"
  local delay="${ODP_CANDIDATE_INVOKER_WAIT_SECONDS:-5}"
  local header_file status attempt
  status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 "${url}/operator" || true)"
  if [ "${status}" != "401" ] && [ "${status}" != "403" ]; then
    echo "Error: first-release Web candidate answered an anonymous request with HTTP ${status}; it must be private until promotion." >&2
    return 1
  fi
  header_file="$(mktemp)"
  chmod 600 "${header_file}"
  printf 'X-Serverless-Authorization: Bearer %s\n' "${token}" >"${header_file}"
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 \
      -H "@${header_file}" "${url}/operator" || true)"
    case "${status}" in
      000 | 401 | 403) ;;
      *)
        rm -f "${header_file}"
        return 0
        ;;
    esac
    if [ "${attempt}" -lt "${attempts}" ]; then
      sleep "${delay}"
    fi
  done
  rm -f "${header_file}"
  echo "Error: smoke identity was not admitted to the private Web candidate (last HTTP ${status})." >&2
  return 1
}

# ODP-DEV-PRIVATE-API-TRANSPORT-AUTH-001: the API service is never public.
# Every caller reaches it through Cloud Run IAM: the Web BFF as the runtime
# identity, and the release's own probes (migration compatibility, candidate
# smoke, live E2E) as the smoke identity. Both get a run.invoker binding scoped
# to this one service -- never a public principal or a project-level role.
# The probes carry a short-lived ID token in X-Serverless-Authorization, which
# Cloud Run checks and strips, so Authorization stays free for the
# application's own bearer token and an anonymous app request stays anonymous.
# The audience is always the API's stable service URL: Cloud Run accepts that
# audience on revision tag URLs too, and it is never the Web service's URL.
grant_api_service_invokers() {
  local service="$1" member
  shift
  grant_service_invoker "${service}" "serviceAccount:${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}" \
    || return 1
  grant_service_invoker "${service}" "serviceAccount:${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}" \
    || return 1
  for member in "$@"; do
    grant_service_invoker "${service}" "${member}" || return 1
  done
}

# Mints (or refreshes) ODP_API_INVOKER_TOKEN for the API's stable service URL
# and exports it to the probes. The value is masked in GitHub Actions and is
# never printed or written to a report.
mint_api_invoker_token() {
  local audience="$1"
  if [[ -z "${audience}" ]]; then
    echo "Error: the API service has no stable URL to use as the transport token audience." >&2
    return 1
  fi
  ODP_API_INVOKER_TOKEN="$(gcloud auth print-identity-token \
    --impersonate-service-account="${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}" \
    --audiences="${audience}" \
    --include-email)" || return 1
  if [[ -z "${ODP_API_INVOKER_TOKEN}" ]]; then
    echo "Error: failed to mint the private API transport identity token." >&2
    return 1
  fi
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    echo "::add-mask::${ODP_API_INVOKER_TOKEN}"
  fi
  export ODP_API_INVOKER_TOKEN
}

# Proves the API refuses anonymous callers at the Cloud Run front end, then
# waits (bounded) for the service-scoped invoker binding to admit the smoke
# identity, so a probe never fails on a 403 that is only IAM propagation lag.
wait_for_private_api_invoker() {
  local url="$1"
  local token="$2"
  local attempts="${ODP_API_INVOKER_WAIT_ATTEMPTS:-${ODP_CANDIDATE_INVOKER_WAIT_ATTEMPTS:-24}}"
  local delay="${ODP_API_INVOKER_WAIT_SECONDS:-${ODP_CANDIDATE_INVOKER_WAIT_SECONDS:-5}}"
  local header_file status attempt
  status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 "${url}/platform/version" || true)"
  if [ "${status}" != "401" ] && [ "${status}" != "403" ]; then
    echo "Error: the API service answered an anonymous request with HTTP ${status}; it must stay private." >&2
    return 1
  fi
  header_file="$(mktemp)"
  chmod 600 "${header_file}"
  printf 'X-Serverless-Authorization: Bearer %s\n' "${token}" >"${header_file}"
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 \
      -H "@${header_file}" "${url}/platform/version" || true)"
    case "${status}" in
      000 | 401 | 403) ;;
      *)
        rm -f "${header_file}"
        return 0
        ;;
    esac
    if [ "${attempt}" -lt "${attempts}" ]; then
      sleep "${delay}"
    fi
  done
  rm -f "${header_file}"
  echo "Error: smoke identity was not admitted to the private API service (last HTTP ${status})." >&2
  return 1
}

prepare_private_api_transport() {
  local service="$1"
  local audience="$2"
  shift 2
  grant_api_service_invokers "${service}" "$@" || return 1
  mint_api_invoker_token "${audience}" || return 1
  wait_for_private_api_invoker "${audience}" "${ODP_API_INVOKER_TOKEN}"
}

# Waits (bounded) for the fresh allUsers invoker binding on a first-release Web
# service to propagate to anonymous callers before live E2E runs. IAM bindings
# propagate asynchronously, so without this the anonymous /operator check in
# check_live_e2e_gate can fail on a 403.
wait_for_public_service_invoker() {
  local url="$1"
  local attempts="${ODP_PUBLIC_INVOKER_WAIT_ATTEMPTS:-${ODP_CANDIDATE_INVOKER_WAIT_ATTEMPTS:-24}}"
  local delay="${ODP_PUBLIC_INVOKER_WAIT_SECONDS:-${ODP_CANDIDATE_INVOKER_WAIT_SECONDS:-5}}"
  local status attempt
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 "${url}/operator" || true)"
    case "${status}" in
      000 | 401 | 403) ;;
      *)
        return 0
        ;;
    esac
    if [ "${attempt}" -lt "${attempts}" ]; then
      sleep "${delay}"
    fi
  done
  echo "Error: public invocation was not admitted on the promoted Web service (last HTTP ${status})." >&2
  return 1
}

service_snapshot_url() {
  local snapshot="$1"
  if [ "$(python3 "${ODP_TRAFFIC_HELPER}" exists --description="${snapshot}")" != "true" ]; then
    printf ''
    return
  fi
  python3 "${ODP_TRAFFIC_HELPER}" service-url --description="${snapshot}"
}

tagged_revision() {
  local description="$1"
  local tag="$2"
  python3 "${ODP_TRAFFIC_HELPER}" tagged-revision \
    --description="${description}" \
    --tag="${tag}"
}

tagged_revision_url() {
  local description="$1"
  local tag="$2"
  python3 "${ODP_TRAFFIC_HELPER}" tagged-url \
    --description="${description}" \
    --tag="${tag}"
}

# Fails unless the pre-deploy snapshot proves this attempt's candidate tag and
# revision name are new to the service (cloud_run_traffic.py candidate-unused).
assert_candidate_unused() {
  local snapshot="$1"
  local tag="$2"
  local revision="$3"
  python3 "${ODP_TRAFFIC_HELPER}" candidate-unused \
    --description="${snapshot}" \
    --tag="${tag}" \
    --revision="${revision}" || {
    echo "Error: candidate ${revision} (tag ${tag}) is not new to its service; refusing before any Cloud Run mutation." >&2
    return 1
  }
}

promote_service_traffic() {
  local service="$1"
  local revision="$2"
  echo "Promoting ${service} revision ${revision} to 100% traffic..."
  gcloud run services update-traffic "${service}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --to-revisions="${revision}=100" \
    --quiet || return 1
  verify_service_traffic "${service}" "${revision}=100"
}

verify_service_traffic() {
  local service="$1" expected="$2" readback actual
  readback="$(mktemp)"
  if ! gcloud run services describe "${service}" --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" --format=json >"${readback}"; then
    rm -f "${readback}"
    return 1
  fi
  actual="$(python3 "${ODP_TRAFFIC_HELPER}" restore-arg --description="${readback}")" || { rm -f "${readback}"; return 1; }
  rm -f "${readback}"
  [ "${actual}" = "${expected}" ] || { echo "Error: traffic readback drift for ${service}." >&2; return 1; }
}

restore_service_traffic() {
  local service="$1"
  local snapshot="$2"
  local exists
  exists="$(python3 "${ODP_TRAFFIC_HELPER}" exists --description="${snapshot}")" || return 1
  if [ "${exists}" != "true" ]; then
    local existing
    existing="$(gcloud run services list \
      --region="${GCP_REGION}" \
      --project="${GCP_PROJECT}" \
      --filter="metadata.name=${service}" \
      --format='value(metadata.name)')" || return 1
    if [ -z "${existing}" ]; then
      return 0
    fi
    if [ "${existing}" != "${service}" ]; then
      echo "Error: Cloud Run rollback lookup for '${service}' was ambiguous: ${existing}" >&2
      return 1
    fi
    echo "Deleting bootstrap candidate service ${service}; it did not exist before this release..." >&2
    gcloud run services delete "${service}" \
      --region="${GCP_REGION}" \
      --project="${GCP_PROJECT}" \
      --quiet || return 1
    existing="$(gcloud run services list --region="${GCP_REGION}" --project="${GCP_PROJECT}" \
      --filter="metadata.name=${service}" --format='value(metadata.name)')" || return 1
    if [ -n "${existing}" ]; then
      echo "Error: deleted bootstrap service '${service}' is still present in readback." >&2
      return 1
    fi
    return 0
  fi
  local traffic
  traffic="$(python3 "${ODP_TRAFFIC_HELPER}" restore-arg --description="${snapshot}")" || return 1
  echo "Restoring ${service} traffic to ${traffic}..." >&2
  gcloud run services update-traffic "${service}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --to-revisions="${traffic}" \
    --quiet || return 1
  verify_service_traffic "${service}" "${traffic}"
}

# Which recovery this release can actually perform, read from what was captured
# before any runtime mutation rather than from what the operator expected.
#
# ODP-FIRST-RELEASE-ROLLBACK-RECOVERY-001: a first release into an empty target
# has no previous version, so "rolling back" would name a version that does not
# exist. `restore_service_traffic` has always done the right thing here -- it
# deletes the bootstrap candidate -- but the failure path announced a traffic
# restore either way, which is the one moment an operator reads the log to learn
# whether the old version is back.
#
# ODP-DEV-EGRESS-READBACK-RECOVERY-001: this helper and restore_service_traffic
# run inside the deploy script's EXIT trap. There a bare `return` reports the
# status of the last command before the trap -- the failed deployment step --
# not the helper's own outcome, so a completed recovery read back as failed.
# Every success path in trap-reachable helpers returns 0 explicitly.
release_recovery_mode() {
  local api_snapshot="$1"
  local web_snapshot="$2"
  local api_exists web_exists
  if ! api_exists="$(python3 "${ODP_TRAFFIC_HELPER}" exists --description="${api_snapshot}")" \
    || ! web_exists="$(python3 "${ODP_TRAFFIC_HELPER}" exists --description="${web_snapshot}")"; then
    echo "Error: cannot determine whether a previous API/Web release exists; recovery mode is unknown." >&2
    return 1
  fi
  if [ "${api_exists}" = "true" ] || [ "${web_exists}" = "true" ]; then
    printf 'rollback'
    return 0
  fi
  if [ "${api_exists}" = "false" ] && [ "${web_exists}" = "false" ]; then
    printf 'initial-release-cleanup'
    return 0
  fi
  echo "Error: API/Web pre-deploy snapshot has an invalid existence value; recovery mode is unknown." >&2
  return 1
}

delete_candidate_job() {
  local job="$1"
  local existing
  if ! existing="$(gcloud run jobs list \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --filter="metadata.name=${job}" \
    --format='value(metadata.name)')"; then
    echo "Error: cannot read back candidate Cloud Run Job '${job}' for cleanup." >&2
    return 1
  fi
  if [ -z "${existing}" ]; then
    return 0
  fi
  if [ "${existing}" != "${job}" ]; then
    echo "Error: candidate Cloud Run Job lookup for '${job}' was ambiguous: ${existing}" >&2
    return 1
  fi
  echo "Deleting first-release candidate Cloud Run Job '${job}'..." >&2
  gcloud run jobs delete "${job}" \
    --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --quiet
}

cleanup_initial_release_candidates() {
  local failed=0
  local job
  for job in "$@"; do
    delete_candidate_job "${job}" || failed=1
  done
  return "${failed}"
}

rollback_release_traffic() {
  local api_service="$1"
  local api_snapshot="$2"
  local web_service="$3"
  local web_snapshot="$4"
  local failed=0

  restore_service_traffic "${api_service}" "${api_snapshot}" || failed=1
  restore_service_traffic "${web_service}" "${web_snapshot}" || failed=1
  return "${failed}"
}

capture_scheduler_trigger() {
  local trigger="$1"
  local output="$2"
  local existing
  local validation_args=()
  if [ "${3:-}" = "identity-only" ]; then
    validation_args=(--identity-only)
  fi
  existing="$(gcloud scheduler jobs list \
    --location="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --filter="name=projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${trigger}" \
    --format='value(name)')" || return 1
  if [ -n "${existing}" ]; then
    # value(name) renders the job ID, not the full resource name, on the gcloud
    # releases in use; accept either form, but only as one exact line.
    if [ "${existing}" != "${trigger}" ] \
      && [ "${existing}" != "projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${trigger}" ]; then
      echo "Error: ambiguous scheduler lookup for ${trigger}." >&2
      return 1
    fi
    gcloud scheduler jobs describe "${trigger}" \
      --location="${GCP_REGION}" \
      --project="${GCP_PROJECT}" \
      --format=json >"${output}" || return 1
    python3 "${ODP_SCHEDULER_HELPER}" validate --description="${output}" --trigger="${trigger}" \
      --project="${GCP_PROJECT}" --location="${GCP_REGION}" "${validation_args[@]}" || return 1
    if [ "${3:-}" = "with-job-binding" ]; then
      local job description binding
      job="$(python3 "${ODP_SCHEDULER_HELPER}" target-job --description="${output}" \
        --project="${GCP_PROJECT}" --location="${GCP_REGION}" --trigger="${trigger}")" || return 1
      description="$(mktemp)"
      binding="$(mktemp)"
      if ! gcloud run jobs describe "${job}" --region="${GCP_REGION}" --project="${GCP_PROJECT}" --format=json >"${description}" \
        || ! python3 "${ODP_JOB_VALIDATOR}" job-binding --job-description="${description}" \
          --expected-job="projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${job}" --record >"${binding}" \
        || ! python3 "${ODP_SCHEDULER_HELPER}" attach-binding --description="${output}" --binding="${binding}"; then
        rm -f "${description}" "${binding}"
        return 1
      fi
      rm -f "${description}" "${binding}"
      python3 "${ODP_SCHEDULER_HELPER}" recovery --description="${output}" \
        || { rm -f "${output}"; return 1; }
    fi
    # This capture also runs during rollback in a failed deployment's EXIT
    # trap. A bare return there inherits the failed step's status.
    return 0
  fi
  python3 "${ODP_SCHEDULER_HELPER}" write-absent --description="${output}" --trigger="${trigger}" \
    --project="${GCP_PROJECT}" --location="${GCP_REGION}"
}

pause_scheduler_trigger() {
  local trigger="$1" readback state
  readback="$(mktemp)"
  capture_scheduler_trigger "${trigger}" "${readback}" identity-only || { rm -f "${readback}"; return 1; }
  if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${readback}")" = "false" ]; then
    rm -f "${readback}"
    return 0
  fi
  state="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${readback}" --field=state)" || { rm -f "${readback}"; return 1; }
  if [ "${state}" = "ENABLED" ]; then
    gcloud scheduler jobs pause "${trigger}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" --quiet \
      || { rm -f "${readback}"; return 1; }
  fi
  gcloud scheduler jobs describe "${trigger}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" \
    --format=json >"${readback}" || { rm -f "${readback}"; return 1; }
  python3 "${ODP_SCHEDULER_HELPER}" validate --description="${readback}" --trigger="${trigger}" \
    --project="${GCP_PROJECT}" --location="${GCP_REGION}" --identity-only \
    || { rm -f "${readback}"; return 1; }
  state="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${readback}" --field=state)" || { rm -f "${readback}"; return 1; }
  rm -f "${readback}"
  [ "${state}" = "PAUSED" ]
}

# Print the names of the job's executions that have not finished, one per line.
# Same completion rule as the database_target writer inventory: a completion
# time is the only evidence that an execution has stopped, whatever its result.
# An unreadable or unexpected listing fails; it never reads as "nothing running".
unfinished_job_executions() {
  local job="$1" listing
  listing="$(gcloud run jobs executions list --job="${job}" --region="${GCP_REGION}" \
    --project="${GCP_PROJECT}" --format=json)" || return 1
  printf '%s' "${listing}" | python3 -c '
import json
import sys

job = sys.argv[1]
try:
    rows = json.load(sys.stdin)
except ValueError as error:
    raise SystemExit(f"Error: execution list for {job!r} is not JSON: {error}")
if not isinstance(rows, list):
    raise SystemExit(f"Error: execution list for {job!r} is not a JSON array.")
for row in rows:
    if not isinstance(row, dict):
        raise SystemExit(f"Error: execution list for {job!r} holds a non-object entry.")
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    labels = metadata.get("labels") if isinstance(metadata.get("labels"), dict) else {}
    status = row.get("status") if isinstance(row.get("status"), dict) else {}
    name = metadata.get("name") or row.get("name")
    owner = labels.get("run.googleapis.com/job") or row.get("job")
    if not isinstance(name, str) or not name:
        raise SystemExit(f"Error: execution list for {job!r} holds an unnamed execution.")
    if not isinstance(owner, str) or owner.rsplit("/", 1)[-1] != job:
        raise SystemExit(f"Error: execution {name!r} does not belong to job {job!r}.")
    if not (status.get("completionTime") or row.get("completionTime")):
        print(name.rsplit("/", 1)[-1])
' "${job}"
}

# Wait until the jobs the captured triggers target have no unfinished execution.
# Arguments: timeout and poll interval in seconds, then trigger/snapshot pairs.
# One deadline covers all jobs: their triggers are already paused, so the
# executions drain in parallel. Idle must hold for two consecutive reads, one
# interval apart, because a trigger that fired just before its pause can create
# its execution just after the first read. Nothing is ever cancelled here, and
# the durable work queue is not inspected: only running executions matter.
wait_for_trigger_jobs_idle() {
  local timeout="$1" interval="$2"
  local exists job names running deadline idle_reads=0
  local jobs=()
  shift 2
  while [ "$#" -gt 0 ]; do
    exists="$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="$2")" || return 1
    if [ "${exists}" != "false" ]; then
      job="$(python3 "${ODP_SCHEDULER_HELPER}" target-job --description="$2" \
        --project="${GCP_PROJECT}" --location="${GCP_REGION}" --trigger="$1")" || return 1
      jobs+=("${job}")
    fi
    shift 2
  done
  if [ "${#jobs[@]}" -eq 0 ]; then
    echo "No previous scheduler trigger exists; there is no old execution to wait for." >&2
    return 0
  fi
  deadline=$((SECONDS + timeout))
  while true; do
    running=""
    for job in "${jobs[@]}"; do
      if ! names="$(unfinished_job_executions "${job}")"; then
        echo "Error: cannot read the executions of previous Cloud Run Job '${job}'." >&2
        return 1
      fi
      names="${names//$'\n'/, }"
      running+="${names:+ ${job}: ${names};}"
    done
    if [ -z "${running}" ]; then
      idle_reads=$((idle_reads + 1))
      if [ "${idle_reads}" -ge 2 ]; then
        echo "Previous Cloud Run Jobs have no running execution: ${jobs[*]}." >&2
        return 0
      fi
    else
      idle_reads=0
      if [ "${SECONDS}" -ge "${deadline}" ]; then
        echo "Error: previous Cloud Run Job executions still running after ${timeout}s:${running}" >&2
        return 1
      fi
      echo "Waiting for previous Cloud Run Job executions to finish:${running}" >&2
    fi
    sleep "${interval}"
  done
}

verify_release_job() {
  local job="$1" image="$2" release="$3" readback execution_file
  local execution_args=()
  readback="$(mktemp)"
  execution_file="$(mktemp)"
  if [ -n "${4:-}" ]; then
    if ! gcloud run jobs executions describe "$4" --region="${GCP_REGION}" --project="${GCP_PROJECT}" \
      --format=json >"${execution_file}"; then
      rm -f "${readback}" "${execution_file}"
      return 1
    fi
    execution_args=(--execution="${execution_file}" --expected-execution="$4")
  fi
  if ! gcloud run jobs describe "${job}" --region="${GCP_REGION}" --project="${GCP_PROJECT}" \
    --format=json >"${readback}" \
    || ! python3 "${ODP_JOB_VALIDATOR}" job-binding --job-description="${readback}" \
      --expected-job="projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${job}" \
      --expected-image="${image}" --expected-sha="${release}" "${execution_args[@]}"; then
    rm -f "${readback}" "${execution_file}"
    return 1
  fi
  rm -f "${readback}" "${execution_file}"
}

upsert_scheduler_trigger() {
  local trigger="$1" job="$2" image="$3" cron="$4" timezone="$5" account="$6" before="$7" release="$8"
  local candidate
  verify_release_job "${job}" "${image}" "${release}" || return 1
  candidate="$(mktemp)"
  if ! python3 "${ODP_SCHEDULER_HELPER}" candidate --description="${before}" --trigger="${trigger}" \
      --project="${GCP_PROJECT}" --location="${GCP_REGION}" --job="${job}" \
      --cron="${cron}" --time-zone="${timezone}" --service-account="${account}" >"${candidate}" \
    || ! restore_scheduler_trigger "${trigger}" "${candidate}" \
    || ! verify_release_job "${job}" "${image}" "${release}"; then
    rm -f "${candidate}"
    return 1
  fi
  rm -f "${candidate}"
}

verify_scheduler_snapshot() {
  local trigger="$1" snapshot="$2" expected_state="$3" readback
  readback="$(mktemp)"
  if ! capture_scheduler_trigger "${trigger}" "${readback}"; then
    echo "Error: failed to capture or validate readback snapshot for Cloud Scheduler trigger '${trigger}'." >&2
    rm -f "${readback}"
    return 1
  fi
  if ! python3 "${ODP_SCHEDULER_HELPER}" compare --before="${snapshot}" --after="${readback}" --state="${expected_state}"; then
    echo "Error: trigger '${trigger}' readback configuration drift detected." >&2
    rm -f "${readback}"
    return 1
  fi
  rm -f "${readback}"
}

resume_scheduler_trigger() {
  local trigger="$1" job="$2" image="$3" cron="$4" timezone="$5" account="$6" before="$7" release="$8" kind="$9"
  local receipt="${10}" first_state="${11}" candidate readback desired execution current resume_status=0
  python3 "${ODP_SCHEDULER_HELPER}" first-state --state="${first_state}" >/dev/null || return 1
  python3 "${ODP_SCHEDULER_HELPER}" receipt --description="${receipt}" --release="${release}" \
    --job="projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${job}" --image="${image}" --kind="${kind}" || return 1
  execution="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${receipt}" --field=execution_name)" || return 1
  verify_release_job "${job}" "${image}" "${release}" "${execution}" || return 1
  candidate="$(mktemp)"
  readback="$(mktemp)"
  desired="${first_state}"
  if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${before}")" = "true" ]; then
    desired="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${before}" --field=state)" || { rm -f "${candidate}" "${readback}"; return 1; }
  fi
  if ! python3 "${ODP_SCHEDULER_HELPER}" candidate --description="${before}" --trigger="${trigger}" \
      --project="${GCP_PROJECT}" --location="${GCP_REGION}" --job="${job}" \
      --cron="${cron}" --time-zone="${timezone}" --service-account="${account}" >"${candidate}" \
    || ! capture_scheduler_trigger "${trigger}" "${readback}" \
    || ! current="$(python3 "${ODP_SCHEDULER_HELPER}" resume-state --before="${candidate}" --after="${readback}" --state="${desired}")"; then
    rm -f "${candidate}" "${readback}"
    return 1
  fi
  rm -f "${readback}"
  if [ "${12:-resume}" = "verify-only" ] || [ "${current}" = "${desired}" ]; then
    rm -f "${candidate}"
    return 0
  fi
  gcloud scheduler jobs resume "${trigger}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" --quiet || resume_status=$?
  # A lost response is resolved by the exact positive postcondition, never by
  # accepting an unverified RPC failure or changing the intended prior state.
  if ! verify_scheduler_snapshot "${trigger}" "${candidate}" "${desired}" \
    || ! verify_release_job "${job}" "${image}" "${release}" "${execution}"; then
    echo "Error: resume verification failed for '${trigger}' (resume RPC status ${resume_status})." >&2
    rm -f "${candidate}"
    return 1
  fi
  if [ "${resume_status}" -ne 0 ]; then
    echo "Resume RPC for '${trigger}' returned ${resume_status}; exact desired state was read back and verified." >&2
  fi
  rm -f "${candidate}"
}

restore_scheduler_trigger() {
  local trigger="$1"
  local snapshot="$2"
  local failed=0
  local old_job="" old_image="" old_release=""
  python3 "${ODP_SCHEDULER_HELPER}" validate --description="${snapshot}" --trigger="${trigger}" \
    --project="${GCP_PROJECT}" --location="${GCP_REGION}" || return 1
  if python3 "${ODP_SCHEDULER_HELPER}" field --description="${snapshot}" --field=jobBinding.job_name >/dev/null 2>&1; then
    old_job="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${snapshot}" --field=jobBinding.job_name)" || return 1
    old_image="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${snapshot}" --field=jobBinding.job_image)" || return 1
    old_release="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${snapshot}" --field=jobBinding.release_sha)" || return 1
    verify_release_job "${old_job##*/}" "${old_image}" "${old_release}" || return 1
  fi
  local current
  current="$(mktemp)"
  capture_scheduler_trigger "${trigger}" "${current}" identity-only || { rm -f "${current}"; return 1; }

  echo "Restoring Cloud Scheduler trigger '${trigger}'..." >&2

  if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${snapshot}")" != "true" ]; then
    echo "Trigger '${trigger}' was absent prior to deploy; deleting candidate if present..." >&2
    if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${current}")" = "true" ]; then
      local delete_error retry_readback previous_update current_update
      if ! delete_error="$(gcloud scheduler jobs delete "${trigger}" --location="${GCP_REGION}" \
        --project="${GCP_PROJECT}" --quiet 2>&1)"; then
        printf '%s\n' "${delete_error}" >&2
        if [[ "${delete_error}" == *'ABORTED: sync mutate calls cannot be queued'* ]]; then
          # The preceding create/pause/update may still hold the Scheduler
          # mutation lock. Retry once only for the same installed trigger.
          sleep 15
          retry_readback="$(mktemp)"
          if ! capture_scheduler_trigger "${trigger}" "${retry_readback}"; then
            rm -f "${current}" "${retry_readback}"
            return 1
          fi
          if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${retry_readback}")" = "true" ]; then
            if ! previous_update="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${current}" --field=userUpdateTime)" \
              || ! current_update="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${retry_readback}" --field=userUpdateTime)" \
              || [ "${previous_update}" != "${current_update}" ] \
              || ! python3 "${ODP_SCHEDULER_HELPER}" compare --before="${current}" --after="${retry_readback}"; then
              echo "Error: scheduler trigger '${trigger}' changed or could not be verified before delete retry." >&2
              rm -f "${current}" "${retry_readback}"
              return 1
            fi
            gcloud scheduler jobs delete "${trigger}" --location="${GCP_REGION}" \
              --project="${GCP_PROJECT}" --quiet || echo "Delete retry for '${trigger}' returned an error; verifying absence." >&2
          fi
          rm -f "${retry_readback}"
        fi
      fi
    fi
    capture_scheduler_trigger "${trigger}" "${current}" \
      && python3 "${ODP_SCHEDULER_HELPER}" compare --before="${snapshot}" --after="${current}" || failed=1
    rm -f "${current}"
    [ "${failed}" -eq 0 ] || return 1
    return 0
  fi

  local action="create"
  if [ "$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${current}")" = "true" ]; then
    action="update"
  fi
  rm -f "${current}"

  local gcloud_args=()
  mapfile -d '' gcloud_args < <(python3 "${ODP_SCHEDULER_HELPER}" restore-args \
    --description="${snapshot}" \
    --location="${GCP_REGION}" \
    --project="${GCP_PROJECT}") || failed=1

  if [ "${failed}" -ne 0 ] || [ "${#gcloud_args[@]}" -eq 0 ]; then
    echo "Error: failed to generate restore arguments for trigger '${trigger}'." >&2
    return 1
  fi

  # `gcloud scheduler jobs create http` accepts --headers, while the update
  # command requires --update-headers.  Snapshots are restored through either
  # path, so adapt only the update form here.  The helper emits one combined
  # header map, so a single rewrite covers every restored header.
  if [ "${action}" = "update" ]; then
    local i
    for i in "${!gcloud_args[@]}"; do
      if [[ "${gcloud_args[$i]}" == --headers=* ]]; then
        gcloud_args[$i]="--update-headers=${gcloud_args[$i]#--headers=}"
      fi
    done
    pause_scheduler_trigger "${trigger}" || return 1
    gcloud scheduler jobs update http "${trigger}" --location="${GCP_REGION}" \
      --project="${GCP_PROJECT}" --clear-headers --quiet || return 1
  else
    # Cloud Scheduler has no create-paused flag. Bootstrap with GET, which
    # cannot invoke the POST-only :run endpoint, then pause before installing
    # the actual POST target. This also closes the first-release cron race.
    local bootstrap_args=() arg
    for arg in "${gcloud_args[@]}"; do
      case "${arg}" in
        --message-body=*) ;;
        --http-method=*) bootstrap_args+=(--http-method=GET) ;;
        *) bootstrap_args+=("${arg}") ;;
      esac
    done
    gcloud scheduler jobs create http "${trigger}" "${bootstrap_args[@]}" --quiet || return 1
    gcloud scheduler jobs pause "${trigger}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" --quiet || return 1
    pause_scheduler_trigger "${trigger}" || return 1
    action="update"
    local i
    for i in "${!gcloud_args[@]}"; do
      if [[ "${gcloud_args[$i]}" == --headers=* ]]; then
        gcloud_args[$i]="--update-headers=${gcloud_args[$i]#--headers=}"
      fi
    done
  fi

  if ! gcloud scheduler jobs "${action}" http "${trigger}" "${gcloud_args[@]}" --quiet; then
    echo "Error: failed to ${action} Cloud Scheduler trigger '${trigger}'." >&2
    return 1
  fi

  local desired_state
  desired_state="$(python3 "${ODP_SCHEDULER_HELPER}" field --description="${snapshot}" --field=state)" || return 1
  # The current resource needs identity/state validation to be safely paused;
  # the restored configuration must pass full validation before any resume.
  pause_scheduler_trigger "${trigger}" || return 1
  verify_scheduler_snapshot "${trigger}" "${snapshot}" PAUSED || return 1
  if [ -n "${old_job}" ]; then
    verify_release_job "${old_job##*/}" "${old_image}" "${old_release}" || return 1
  fi
  if [ "${desired_state}" = "ENABLED" ]; then
    local resume_status=0
    gcloud scheduler jobs resume "${trigger}" --location="${GCP_REGION}" \
      --project="${GCP_PROJECT}" --quiet || resume_status=$?
    if ! verify_scheduler_snapshot "${trigger}" "${snapshot}" ENABLED; then
      echo "Error: restored trigger '${trigger}' failed ENABLED readback (resume RPC status ${resume_status})." >&2
      pause_scheduler_trigger "${trigger}" || echo "Error: failed to hold '${trigger}' PAUSED after restore verification failure." >&2
      return 1
    fi
    if [ -n "${old_job}" ] && ! verify_release_job "${old_job##*/}" "${old_image}" "${old_release}"; then
      pause_scheduler_trigger "${trigger}" || echo "Error: failed to hold '${trigger}' PAUSED after Job drift." >&2
      return 1
    fi
  fi

  echo "Cloud Scheduler trigger '${trigger}' successfully restored." >&2
  return 0
}

# DEV-FIX-6D87A6B140C433A0: a cancelled release must not leave the triggers
# paused. The runner signals only the step's entry shell and force-kills it
# after 10 seconds; the deploy script below it may be cut off mid-restore or
# keep running as an orphan. The script therefore keeps a small record in
# SCHEDULER_RECOVERY_DIR that a later step of the same run can finish from:
#
#   process         PID and kernel start time of the deploy script
#   scheduler.json  the sanitized pre-release trigger snapshots
#   worker.json     (cloud_scheduler_trigger.py recovery refuses secrets)
#   migration-job   the migration Job while it may be running, else empty
#   phase           absent: no trigger was touched; pausing: triggers may be
#                   paused or retargeted; restored / committed: settled
#
# Each file is replaced atomically. Without a record directory this is a no-op.
record_release_recovery() {
  local name="$1" value="$2"
  [ -n "${SCHEDULER_RECOVERY_DIR:-}" ] || return 0
  printf '%s\n' "${value}" >"${SCHEDULER_RECOVERY_DIR}/${name}.tmp" || return 1
  mv -f "${SCHEDULER_RECOVERY_DIR}/${name}.tmp" "${SCHEDULER_RECOVERY_DIR}/${name}" || return 1
  return 0
}

# Kernel start time of a live process; empty when it is gone. Together with the
# PID it names one process even if the PID is reused.
release_process_start() {
  awk '{ sub(/.*\) /, ""); if ($1 != "Z") print $20 }' "/proc/$1/stat" 2>/dev/null || true
}

start_release_recovery_record() {
  if [ -e "${SCHEDULER_RECOVERY_DIR}/process" ]; then
    echo "Error: ${SCHEDULER_RECOVERY_DIR} already holds the recovery record of another release attempt." >&2
    return 1
  fi
  mkdir -p "${SCHEDULER_RECOVERY_DIR}" || return 1
  chmod 700 "${SCHEDULER_RECOVERY_DIR}" || return 1
  record_release_recovery process "$$ $(release_process_start "$$")"
}

# Runs before the first pause. The phase is written last, so a record that says
# `pausing` always has its snapshots.
arm_scheduler_recovery() {
  cp "$1" "${SCHEDULER_RECOVERY_DIR}/scheduler.json" || return 1
  cp "$2" "${SCHEDULER_RECOVERY_DIR}/worker.json" || return 1
  record_release_recovery migration-job "" || return 1
  record_release_recovery phase pausing || return 1
  echo "Scheduler trigger recovery record: ${SCHEDULER_RECOVERY_DIR}" >&2
}

# Stopping the gcloud client does not stop its Cloud Run execution, so only the
# execution list can say that the migration ended. Two idle reads, because an
# execution requested just before the interruption can appear after the first.
migration_job_idle() {
  local job="$1" attempt names
  for attempt in 1 2; do
    if ! names="$(unfinished_job_executions "${job}")"; then
      echo "Error: cannot read whether migration Job '${job}' is still running." >&2
      return 1
    fi
    if [ -n "${names}" ]; then
      echo "Error: migration Job '${job}' is still running: ${names//$'\n'/, }." >&2
      return 1
    fi
    [ "${attempt}" -eq 2 ] || sleep 5
  done
  return 0
}

# Restore every trigger/snapshot pair, or hold the triggers PAUSED while the
# migration may still be writing. The first argument is the migration Job when
# this release started it and has not seen it finish, else empty. A trigger that
# did not exist before the release is always removed: that enables nothing.
restore_scheduler_triggers() {
  local migration_job="$1" hold=false failed=0 index exists
  shift
  local pairs=("$@")
  if [ -n "${migration_job}" ]; then
    for ((index = 1; index < ${#pairs[@]}; index += 2)); do
      exists="$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${pairs[index]}")" || exists=unknown
      [ "${exists}" = "false" ] || hold=true
    done
    if [ "${hold}" = "true" ] && migration_job_idle "${migration_job}"; then
      hold=false
    fi
  fi
  for ((index = 0; index < ${#pairs[@]}; index += 2)); do
    exists="$(python3 "${ODP_SCHEDULER_HELPER}" exists --description="${pairs[index + 1]}")" || exists=unknown
    if [ "${hold}" = "false" ] || [ "${exists}" = "false" ]; then
      restore_scheduler_trigger "${pairs[index]}" "${pairs[index + 1]}" || failed=1
      continue
    fi
    failed=1
    if pause_scheduler_trigger "${pairs[index]}"; then
      # The record is deleted with the runner, so the log carries what to restore.
      echo "Error: trigger '${pairs[index]}' is held PAUSED and needs manual recovery once migration Job '${migration_job}' has ended. Recorded state: $(python3 "${ODP_SCHEDULER_HELPER}" field --description="${pairs[index + 1]}" --field=state), target: $(python3 "${ODP_SCHEDULER_HELPER}" field --description="${pairs[index + 1]}" --field=httpTarget.uri)." >&2
    else
      echo "Error: trigger '${pairs[index]}' could not be confirmed PAUSED; check it now." >&2
    fi
  done
  return "${failed}"
}

# Stop a deploy script that outlived its cancelled step. SIGTERM runs its own
# EXIT handler, which also restores API/Web traffic. Bash runs that handler only
# after its foreground command, so a command that is merely waiting (for example
# `gcloud run jobs execute --wait`) is ended after a grace period. The bounds
# leave room for a full restore inside GitHub's 5-minute cancellation limit.
stop_release_process() {
  local dir="$1" pid="" started="" children="" waited
  local grace="${ODP_RELEASE_STOP_GRACE_SECONDS:-20}" limit="${ODP_RELEASE_STOP_LIMIT_SECONDS:-150}"
  read -r pid started <"${dir}/process" || return 1
  if [[ ! "${pid}" =~ ^[1-9][0-9]*$ ]] || [[ ! "${started}" =~ ^[0-9]+$ ]]; then
    echo "Error: the release process record in ${dir} is unreadable." >&2
    return 1
  fi
  [ "$(release_process_start "${pid}")" = "${started}" ] || return 0
  echo "The deploy script (PID ${pid}) is still running; stopping it before any restore." >&2
  children="$(pgrep -P "${pid}" || true)"
  kill -TERM "${pid}" 2>/dev/null || true
  for ((waited = 0; waited < limit; waited++)); do
    [ "$(release_process_start "${pid}")" = "${started}" ] || return 0
    if [ "${waited}" -eq "${grace}" ] && [ -n "${children}" ]; then
      # shellcheck disable=SC2086 # one PID per word
      kill -TERM ${children} 2>/dev/null || true
    fi
    sleep 1
  done
  echo "The deploy script did not finish its own recovery within ${limit}s; killing it." >&2
  kill -KILL "${pid}" 2>/dev/null || true
  sleep 1
  if [ "$(release_process_start "${pid}")" = "${started}" ]; then
    echo "Error: the deploy script (PID ${pid}) cannot be stopped; no trigger was changed by this step." >&2
    return 1
  fi
  return 0
}

# The closing step of an interrupted or failed release. Safe to repeat: a
# settled record is left alone, and an unsettled one restores to the same state.
finalize_release_scheduler_triggers() {
  local dir="$1" phase migration_job
  local SCHEDULER_RECOVERY_DIR="${dir}"
  if [ ! -e "${dir}/process" ]; then
    echo "The deploy script never started; no trigger was changed."
    return 0
  fi
  stop_release_process "${dir}" || return 1
  if [ ! -e "${dir}/phase" ]; then
    echo "The release stopped before pausing any trigger; nothing to restore."
    return 0
  fi
  phase="$(cat "${dir}/phase")" || return 1
  case "${phase}" in
    committed)
      echo "The release is committed; its triggers stay on the new release."
      return 0
      ;;
    restored)
      echo "The triggers were already restored to their recorded targets and states."
      return 0
      ;;
    pausing) ;;
    *)
      echo "Error: unknown release recovery phase '${phase}'; restore the triggers manually." >&2
      return 1
      ;;
  esac
  migration_job="$(cat "${dir}/migration-job")" || return 1
  echo "This step restores Cloud Scheduler triggers only; check API/Web traffic separately." >&2
  if ! restore_scheduler_triggers "${migration_job}" \
    "${SCHEDULER_SCHEDULE_NAME}" "${dir}/scheduler.json" \
    "${WORKER_SCHEDULE_NAME}" "${dir}/worker.json"; then
    echo "Error: Cloud Scheduler triggers '${SCHEDULER_SCHEDULE_NAME}' and '${WORKER_SCHEDULE_NAME}' need manual recovery; do not start another release first (it would record the paused state as the original)." >&2
    return 1
  fi
  record_release_recovery phase restored
}

# ODP-DEV-EGRESS-READBACK-RECOVERY-001: read the VPC egress setting back from a
# `gcloud run jobs describe --format=json` payload on stdin and print it in its
# canonical v2 form. gcloud returns the v1 Job shape, where the setting lives in
# the execution-template annotation `run.googleapis.com/vpc-access-egress`
# (`all-traffic`); the v2 Admin API shape carries `vpcAccess.egress`
# (`ALL_TRAFFIC`). Every known location is read, and the readback fails closed
# when no location carries a value, when a value is not a recognised egress
# setting, or when two locations disagree. A recognised `private-ranges-only`
# readback is printed as PRIVATE_RANGES_ONLY so the caller can refuse it with
# the observed value on record.
cloud_run_job_vpc_egress() {
  python3 -c '
import json
import sys

ANNOTATION = "run.googleapis.com/vpc-access-egress"
CANONICAL = {
    "all": "ALL_TRAFFIC",
    "all-traffic": "ALL_TRAFFIC",
    "ALL_TRAFFIC": "ALL_TRAFFIC",
    "private-ranges-only": "PRIVATE_RANGES_ONLY",
    "PRIVATE_RANGES_ONLY": "PRIVATE_RANGES_ONLY",
}
PATHS = (
    ("spec", "template", "metadata", "annotations", ANNOTATION),
    ("metadata", "annotations", ANNOTATION),
    ("template", "template", "vpcAccess", "egress"),
    ("template", "vpcAccess", "egress"),
    ("spec", "template", "spec", "template", "spec", "vpcAccess", "egress"),
    ("vpcAccess", "egress"),
)

try:
    payload = json.load(sys.stdin)
except ValueError as error:
    raise SystemExit(f"Error: Cloud Run Job readback is not JSON: {error}")
if not isinstance(payload, dict):
    raise SystemExit("Error: Cloud Run Job readback is not a JSON object.")

observed = {}
for path in PATHS:
    value = payload
    for key in path:
        if not isinstance(value, dict) or key not in value:
            break
        value = value[key]
    else:
        location = ".".join(path)
        if not isinstance(value, str) or value not in CANONICAL:
            raise SystemExit(
                f"Error: Cloud Run Job VPC egress at {location} is not a recognised "
                f"setting: {value!r}"
            )
        observed[location] = CANONICAL[value]

if not observed:
    raise SystemExit("Error: Cloud Run Job readback carries no VPC egress setting.")
if len(set(observed.values())) != 1:
    raise SystemExit(f"Error: Cloud Run Job VPC egress readback is contradictory: {observed}")
print(next(iter(observed.values())))
'
}
