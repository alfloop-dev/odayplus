#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

# One original Playwright producer for the full packet. The existing native
# fixture calls only this phase while it owns SQL/session/worker lifetime;
# stack setup, source binding, compilation and cleanup remain below.
PLAYWRIGHT_COMMAND=(
  npx playwright test
  tests/e2e/e2e-network-find-areas-api-binding.spec.ts
  tests/e2e/e2e-operator-console.spec.ts
  tests/e2e/market_intelligence.spec.ts
  tests/e2e/operator-assisted-listing-intake-a11y.spec.ts
  tests/e2e/operator-assisted-listing-intake-mobile.spec.ts
  tests/e2e/operator-assisted-listing-intake.spec.ts
  tests/e2e/operator-governance.spec.ts
  tests/e2e/operator-growth.spec.ts
  tests/e2e/operator-network-assisted-intake.spec.ts
  tests/e2e/operator-network-listings.spec.ts
  tests/e2e/operator-network-rebalance.spec.ts
  tests/e2e/operator-network-review.spec.ts
  tests/e2e/operator-network-scoring.spec.ts
  tests/e2e/operator-shell-layout.spec.ts
  tests/e2e/operator-shell-today.spec.ts
  tests/e2e/operator-store-ops.spec.ts
  tests/e2e/product-e2e-env.spec.ts
  tests/e2e/shell-resource-binding.spec.ts
  --workers=1
  --retries=0
  --trace=retain-on-failure
  --project=chromium
  --reporter=json
)
if [[ "${1:-}" == "--native-playwright-phase" ]]; then
  : "${ODP_NATIVE_BROWSER_SCENARIO_FILE:?Owned native browser context required}"
  : "${ODP_E2E_PLAYWRIGHT_EXIT_FILE:?Original runner exit receipt required}"
  : "${PLAYWRIGHT_JSON_OUTPUT_NAME:?Original Playwright payload required}"
  test "${ODP_NATIVE_BROWSER_PRODUCT_PHASE:-}" = "1"
  test "${ODP_OPERATOR_PRODUCT_GATE:-}" = "1"
  test "${ODP_E2E_TESTED_SOURCE_SHA:-}" = "$(git rev-parse HEAD)"
  test "${ODP_E2E_TESTED_TREE_SHA:-}" = "$(git rev-parse HEAD^{tree})"
  if "${PLAYWRIGHT_COMMAND[@]}"; then
    phase_status=0
  else
    phase_status=$?
  fi
  printf '%s\n' "$phase_status" >"$ODP_E2E_PLAYWRIGHT_EXIT_FILE"
  exit "$phase_status"
fi
# Without arguments this script supervises one execution: it starts itself again
# with --stages, waits for that process to end, removes the stack and only then
# publishes the receipt. The process that ran the stages cannot vouch for its own exit.
if [[ "$#" -ne 0 && "$*" != "--stages" ]]; then
  printf 'Unknown product E2E runner argument\n' >&2
  exit 2
fi
if [[ "${1:-}" == "--stages" ]]; then
  : "${ODP_E2E_RUN_DIR:?Private directory of the supervising runner required}"
  : "${ODP_E2E_PACKET_DIR:?Private output of the supervising runner required}"
  : "${ODP_E2E_RUN_ID:?Execution id of the supervising runner required}"
fi

EVIDENCE_DIR="docs/evidence/e2e"
PRODUCT_RECEIPT="$EVIDENCE_DIR/PRODUCT_E2E_EXECUTION_RECEIPT.json"
if [[ "${1:-}" != "--stages" ]]; then
  # One execution owns the shared evidence directory from here until its last
  # process has ended; the stages inherit the lock. A second one changes nothing.
  mkdir -p "$EVIDENCE_DIR"
  exec {evidence_lock}<"$EVIDENCE_DIR"
  if ! flock --nonblock "$evidence_lock"; then
    printf 'Another product E2E run still owns %s: nothing was started or changed\n' "$EVIDENCE_DIR" >&2
    exit 75
  fi
  # Invalidate any earlier completion receipt before sourcing env, creating temp
  # dirs, generating a UUID, or touching the diagnostics path.
  rm -f "$PRODUCT_RECEIPT"
fi

if [[ -f .env.e2e ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env.e2e
  set +a
elif [[ -f .env.e2e.example ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env.e2e.example
  set +a
fi

PROJECT="${ODP_E2E_PROJECT:-oday-plus-e2e}"
WEB_PORT="${ODP_E2E_WEB_PORT:-3100}"
API_PORT="${ODP_E2E_API_PORT:-8099}"
SOURCE_STUB_PORT="${ODP_E2E_SOURCE_STUB_PORT:-8077}"
export ODP_SCORE_BROWSER_API_URL="http://127.0.0.1:${ODP_SCORE_BROWSER_API_PORT:-38299}"
export ODP_SCORE_BROWSER_WEB_URL="http://127.0.0.1:${ODP_SCORE_BROWSER_WEB_PORT:-38300}"
export ODP_SCORE_BROWSER_CONTROL_KEY="synthetic-browser-control-20261013-local-only"
DIAGNOSTICS_DIR="${ODP_E2E_DIAGNOSTICS_DIR:-.odp_data/e2e-diagnostics}"
NATIVE_WORKER_FAILURE_FILE="${DIAGNOSTICS_DIR}/native-worker-failure.json"
NATIVE_VERIFICATION_FILE="${DIAGNOSTICS_DIR}/native-verification.json"
COMPOSE=(docker compose -p "$PROJECT" -f infra/docker/docker-compose.e2e.yml)
export PATH="/home/lupin/.local/bin:$PATH"

if command -v uv >/dev/null 2>&1; then
  PYTHON_COMMAND=(uv run --frozen python)
elif [[ -f /home/lupin/oday-plus/.venv/bin/python3 ]]; then
  PYTHON_COMMAND=(/home/lupin/oday-plus/.venv/bin/python3)
else
  PYTHON_COMMAND=(python3)
fi

# Whatever ends a run that did not succeed as a whole, it leaves no receipt.
discard_run() {
  local status=$?
  trap - EXIT
  if [[ "$status" -ne 0 ]]; then
    rm -f "$PRODUCT_RECEIPT"
  fi
  rm -rf "${ODP_E2E_PACKET_DIR:-}"
  exit "$status"
}

supervise() {
  local stopped="" stages_pid="" publishing=0
  local runner_exit=0 cleanup_exit=0 receipt_exit=0
  local -a stage_args=()
  local stage_text="" raw refused_receipt="$DIAGNOSTICS_DIR/refused-receipt.json"

  ODP_E2E_PACKET_DIR=""
  trap discard_run EXIT
  mkdir -p "$DIAGNOSTICS_DIR"
  # An earlier run's native outcome must not survive any exit of this one.
  rm -f "$NATIVE_WORKER_FAILURE_FILE" "$NATIVE_VERIFICATION_FILE" "$refused_receipt"

  ODP_E2E_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  local started_at
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ODP_E2E_RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/odp-product-e2e.XXXXXX")"
  # Same filesystem as the evidence, so that moving a file there is atomic.
  mkdir -p "$ROOT_DIR/.odp_data"
  ODP_E2E_PACKET_DIR="$(mktemp -d "$ROOT_DIR/.odp_data/product-e2e-packet.XXXXXX")"
  export ODP_E2E_RUN_DIR ODP_E2E_PACKET_DIR ODP_E2E_RUN_ID

  # A stopped execution has no receipt, even if it is stopped after publishing it.
  on_stop() {
    stopped="$1"
    if [[ "$publishing" == "1" ]]; then
      exit "$stopped"
    fi
    if [[ -n "$stages_pid" ]]; then
      kill -INT -- "-$stages_pid" 2>/dev/null || true
    fi
  }
  trap 'on_stop 130' INT
  trap 'on_stop 143' TERM
  trap 'on_stop 129' HUP

  # Job control gives the stages their own process group, so stopping them also
  # stops the browser and pytest below them and lets those clean up.
  set -m
  bash "$ROOT_DIR/delivery_toolchain/e2e/run_product_e2e.sh" --stages </dev/null &
  stages_pid=$!
  set +m
  wait "$stages_pid" || runner_exit=$?
  # A trapped signal ends that wait early; the stages may still be stopping.
  while kill -0 "$stages_pid" 2>/dev/null; do
    wait "$stages_pid" || runner_exit=$?
  done
  # Whatever the stages left behind must not write into the evidence any more.
  kill -TERM -- "-$stages_pid" 2>/dev/null || true
  stages_pid=""

  if [[ -e "$ODP_E2E_RUN_DIR/compose-started" ]]; then
    # Startup, fixture seeding and readiness failures must retain their logs
    # before disposable volumes and containers disappear.
    "${COMPOSE[@]}" ps >"${DIAGNOSTICS_DIR}/compose-ps.txt" 2>&1 || true
    "${COMPOSE[@]}" logs --no-color --tail=200 >"${DIAGNOSTICS_DIR}/compose-tail.log" 2>&1 || true
    "${COMPOSE[@]}" logs --no-color --tail=200 score-postgres >"${DIAGNOSTICS_DIR}/score-postgres-tail.log" 2>&1 || true
    if [[ "${ODP_E2E_KEEP_STACK:-0}" == "1" ]]; then
      cleanup_exit="kept"
    else
      "${COMPOSE[@]}" down --remove-orphans --volumes || cleanup_exit=$?
    fi
  fi
  if [[ -s "$ODP_E2E_RUN_DIR/stages" ]]; then
    while IFS= read -r line; do
      stage_args+=(--stage "$line")
      stage_text+=" $line"
    done <"$ODP_E2E_RUN_DIR/stages"
  fi
  if ! rm -rf "$ODP_E2E_RUN_DIR" && [[ "$cleanup_exit" == "0" ]]; then
    cleanup_exit=1
  fi

  # The raw results of a failed run are its diagnosis. Without a receipt they
  # prove nothing: only the receipt says that the whole run succeeded.
  for raw in raw_playwright_results.json raw_pytest_results.json; do
    if [[ -e "$ODP_E2E_PACKET_DIR/$raw" ]]; then
      mv -f "$ODP_E2E_PACKET_DIR/$raw" "$EVIDENCE_DIR/$raw"
    fi
  done

  printf "Product E2E diagnostics written to %s\n" "$DIAGNOSTICS_DIR"
  printf "Runner status:%s runner=%s cleanup=%s\n" "$stage_text" "$runner_exit" "$cleanup_exit"

  # The original test or startup exit always wins over a teardown error.
  if [[ -n "$stopped" ]]; then
    printf 'Stopped by a signal: no completion receipt\n' >&2
    exit "$stopped"
  fi
  if [[ "${#stage_args[@]}" -ne 10 ]]; then  # five stages, two arguments each
    printf 'The stages did not all run: no completion receipt\n' >&2
    exit "$((runner_exit ? runner_exit : 1))"
  fi
  if [[ "$cleanup_exit" == "kept" ]]; then
    printf 'ODP_E2E_KEEP_STACK=1 left the stack running: no completion receipt\n' >&2
    exit "$runner_exit"
  fi

  publishing=1
  "${PYTHON_COMMAND[@]}" delivery_toolchain/e2e/generate_product_e2e_receipt.py \
    --run-id "$ODP_E2E_RUN_ID" \
    --output "$ODP_E2E_PACKET_DIR/receipt.json" \
    --started-at "$started_at" \
    --runner-exit "$runner_exit" \
    --cleanup-exit "$cleanup_exit" \
    "${stage_args[@]}" || receipt_exit=$?
  for status in "$runner_exit" "$cleanup_exit" "$receipt_exit"; do
    if [[ "$status" -ne 0 ]]; then
      if [[ -e "$ODP_E2E_PACKET_DIR/receipt.json" ]]; then
        mv -f "$ODP_E2E_PACKET_DIR/receipt.json" "$refused_receipt"
      fi
      exit "$status"
    fi
  done
  # The last step, and one rename: before it there is no receipt at all.
  mv -f "$ODP_E2E_PACKET_DIR/receipt.json" "$PRODUCT_RECEIPT"
  exit 0
}

if [[ "${1:-}" != "--stages" ]]; then
  supervise
fi

# From here on: the stages of one execution, run by the supervisor above.
trap 'exit 130' INT
trap 'exit 143' TERM
PLAYWRIGHT_PAYLOAD="$ODP_E2E_RUN_DIR/playwright-payload.json"
export ODP_E2E_PLAYWRIGHT_EXIT_FILE="$ODP_E2E_RUN_DIR/playwright-exit"
NATIVE_VERIFICATION_RESULT="$ODP_E2E_RUN_DIR/native-verification"
: >"$PLAYWRIGHT_PAYLOAD"

stage_ended() {
  printf '%s=%s\n' "$1" "$2" >>"$ODP_E2E_RUN_DIR/stages"
}

TESTED_SOURCE_SHA="$(git rev-parse HEAD)"
TESTED_TREE_SHA="$(git rev-parse HEAD^{tree})"
export ODP_E2E_TESTED_SOURCE_SHA="$TESTED_SOURCE_SHA"
export ODP_E2E_TESTED_TREE_SHA="$TESTED_TREE_SHA"

while IFS= read -r dirty_path; do
  case "$dirty_path" in
    docs/evidence/e2e/raw_playwright_results.json|\
    docs/evidence/e2e/raw_pytest_results.json|\
    docs/evidence/e2e/PRODUCT_E2E_EXECUTION_RECEIPT.json)
      ;;
    "")
      ;;
    *)
      printf "Refusing E2E run with non-evidence tracked change: %s\n" "$dirty_path" >&2
      exit 2
      ;;
  esac
done < <(
  {
    git diff --name-only HEAD
    git diff --cached --name-only HEAD
  } | sort -u
)

: "${INTAKE_TEST_DATABASE_URL:?Bind the same job-owned PostGIS service for the original native scratch allocator}"
"${PYTHON_COMMAND[@]}" delivery_toolchain/e2e/check_chromium_prerequisites.py

python3 - "$DIAGNOSTICS_DIR/source-identity.json" "$TESTED_SOURCE_SHA" "$TESTED_TREE_SHA" <<'PY'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps({
    "diagnostic_only": True,
    "canonical_receipt": False,
    "source_sha": sys.argv[2],
    "tree_sha": sys.argv[3],
    "created_at": datetime.now(timezone.utc).isoformat(),
}, indent=2) + "\n", encoding="utf-8")
PY

: >"$ODP_E2E_RUN_DIR/compose-started"
"${COMPOSE[@]}" down --remove-orphans --volumes
"${COMPOSE[@]}" up -d --build

python3 delivery_toolchain/e2e/seed_product_e2e_data.py \
  --wait \
  --api-url "http://127.0.0.1:${API_PORT}" \
  --source-stub-url "http://127.0.0.1:${SOURCE_STUB_PORT}" \
  --web-url "http://127.0.0.1:${WEB_PORT}" \
  --diagnostics-dir "$DIAGNOSTICS_DIR"

python3 - "http://127.0.0.1:${WEB_PORT}/operator?ws=network" <<'PY'
import os
import sys
import time
import urllib.error
import urllib.request

for url in (os.environ["ODP_SCORE_BROWSER_API_URL"] + "/_synthetic/health", os.environ["ODP_SCORE_BROWSER_WEB_URL"], sys.argv[1]):
    deadline = time.monotonic() + 120
    while True:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    break
        except (OSError, urllib.error.URLError):
            pass
        if time.monotonic() >= deadline:
            raise SystemExit("Synthetic PostgreSQL browser composition did not become ready: " + url)
        time.sleep(1)
PY

printf -v PLAYWRIGHT_COMMAND_TEXT '%q ' "${PLAYWRIGHT_COMMAND[@]}"
PLAYWRIGHT_COMMAND_TEXT="${PLAYWRIGHT_COMMAND_TEXT% }"
PLAYWRIGHT_VERSION="$(npx playwright --version)"
PLAYWRIGHT_STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# The existing URL_MANUAL fixture owns the native context until this ONE full
# Playwright phase and its independent SQL verification have both finished.
# Do not redirect the POC/retained-PG consumers to that native origin.
if ODP_API_BASE_URL="http://127.0.0.1:${API_PORT}" \
  ODP_API_PORT="$API_PORT" \
  OPSBOARD_PORT="$WEB_PORT" \
  ODP_PLAYWRIGHT_REUSE_EXISTING=1 \
  ODP_OPERATOR_PRODUCT_GATE=1 \
  ODP_NATIVE_BROWSER_PRODUCT_PHASE=1 \
  ODP_NATIVE_WORKER_FAILURE_FILE="$NATIVE_WORKER_FAILURE_FILE" \
  ODP_NATIVE_VERIFICATION_RESULT_FILE="$NATIVE_VERIFICATION_RESULT" \
  PLAYWRIGHT_JSON_OUTPUT_NAME="$PLAYWRIGHT_PAYLOAD" \
  "${PYTHON_COMMAND[@]}" -m pytest -q \
    tests/integration/test_native_matching_case_command_postgresql.py::test_native_browser_password_session_and_registered_worker_read_real_persisted_result \
    -k URL_MANUAL; then
  native_status=0
else
  native_status=$?
fi
stage_ended native "$native_status"
if [[ -s "$NATIVE_WORKER_FAILURE_FILE" ]]; then
  printf 'Native synthetic worker failure recorded at %s\n' "$NATIVE_WORKER_FAILURE_FILE" >&2
fi
# Retain the actual Playwright terminal exit separately from bootstrap/SQL
# verification. An absent receipt is unknown/failure, never inferred success.
playwright_status=2
if [[ -s "$ODP_E2E_PLAYWRIGHT_EXIT_FILE" ]]; then
  read -r playwright_status <"$ODP_E2E_PLAYWRIGHT_EXIT_FILE"
else
  printf 'Playwright phase supplied no terminal exit receipt\n' >&2
fi
PLAYWRIGHT_ENDED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Bind the reconciled SQL result to this run and to the native pytest exit. A
# passing browser never fills in for it: without a same-run result the record
# carries the exits and worker errors only, and this runner fails.
if python3 - "$NATIVE_VERIFICATION_RESULT" "$NATIVE_WORKER_FAILURE_FILE" "$NATIVE_VERIFICATION_FILE" \
  "$native_status" "$playwright_status" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

result_path, failure_path, output_path = map(Path, sys.argv[1:4])
native_exit, playwright_exit = map(int, sys.argv[4:6])
identity = {
    "run_id": os.environ["ODP_E2E_RUN_ID"],
    "source": {
        "commit_sha": os.environ["ODP_E2E_TESTED_SOURCE_SHA"],
        "tree_sha": os.environ["ODP_E2E_TESTED_TREE_SHA"],
    },
}
evidence_keys = {
    "profile", "web_mode", "browser_returncode", "worker_errors", "confirmed_intake_id", "resolved_listing_id",
    "new_url_manual_admissions", "pure_manual_admissions", "new_url_parser_admissions", "new_url_matches",
}


def load(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


result, failure = load(result_path), load(failure_path)
problem = None
if native_exit != 0:
    problem = f"native verification exited {native_exit}"
elif failure_path.exists():
    problem = "native worker failure was recorded"
elif result is None:
    problem = "native verification supplied no readable result"
elif any(result.get(key) != value for key, value in identity.items()):
    problem = "native verification result belongs to another run or source"
elif set(result) != evidence_keys | set(identity):
    problem = "native verification result has missing or unexpected fields"
elif result["browser_returncode"] != playwright_exit or playwright_exit != 0:
    problem = "native verification and Playwright exits disagree"
elif result["worker_errors"] != [] or not all(result[key] for key in evidence_keys - {"browser_returncode", "worker_errors"}):
    problem = "native verification result is incomplete"

if problem is None:
    record = {**result, "native_exit_code": native_exit, "environment": "isolated_stack"}
else:
    first = (failure or {}).get("first_failure") or {}
    kept = {key: first[key] for key in ("kind", "stage", "error_class", "error_code", "occurred_at") if key in first}
    record = {**identity, "native_exit_code": native_exit, "browser_returncode": playwright_exit,
              "worker_errors": [kept] if kept else [], "failure": problem}
output_path.parent.mkdir(parents=True, exist_ok=True)
encoded = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
fd, tmp_name = tempfile.mkstemp(dir=output_path.parent, prefix=f".{output_path.name}.", suffix=".tmp")
try:
    with os.fdopen(fd, "wb") as handle:
        handle.write(encoded)
    os.replace(tmp_name, output_path)
except BaseException:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    raise
if problem is not None:
    raise SystemExit("Native verification not established: " + problem)
PY
then
  native_handoff_status=0
else
  native_handoff_status=$?
fi
stage_ended native_handoff "$native_handoff_status"
stage_ended playwright "$playwright_status"

# The recorder is the only writer of the sealed artifact, so this runner only
# passes the record's path. Sealing it belongs to DEV-FIX-566894C65FA2F9DD.
if ODP_E2E_NATIVE_VERIFICATION_FILE="$NATIVE_VERIFICATION_FILE" \
  python3 delivery_toolchain/e2e/record_playwright_results.py \
  --payload "$PLAYWRIGHT_PAYLOAD" \
  --output "$ODP_E2E_PACKET_DIR/raw_playwright_results.json" \
  --source-sha "$TESTED_SOURCE_SHA" \
  --tree-sha "$TESTED_TREE_SHA" \
  --command "$PLAYWRIGHT_COMMAND_TEXT" \
  --version "$PLAYWRIGHT_VERSION" \
  --started-at "$PLAYWRIGHT_STARTED_AT" \
  --ended-at "$PLAYWRIGHT_ENDED_AT" \
  --exit-code "$playwright_status" \
  --project chromium \
  --workers 1 \
  --retries 0; then
  playwright_record_status=0
else
  playwright_record_status=$?
fi
stage_ended recorder "$playwright_record_status"

# Runs run_python_e2e_tests.py into a private file and seals it with this run's id.
if "${PYTHON_COMMAND[@]}" delivery_toolchain/e2e/generate_product_e2e_receipt.py \
  --pytest-stage --run-id "$ODP_E2E_RUN_ID" --output "$ODP_E2E_PACKET_DIR/raw_pytest_results.json"; then
  pytest_status=0
else
  pytest_status=$?
fi
stage_ended pytest "$pytest_status"

for status in \
  "$native_status" \
  "$native_handoff_status" \
  "$playwright_status" \
  "$playwright_record_status" \
  "$pytest_status"; do
  if [[ "$status" -ne 0 ]]; then
    exit "$status"
  fi
done
exit 0
