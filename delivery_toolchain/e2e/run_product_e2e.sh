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
  # dirs, generating a UUID, or touching the diagnostics path. A killed run may
  # also have left one it had not published yet.
  rm -f "$PRODUCT_RECEIPT" "$EVIDENCE_DIR"/.*PRODUCT_E2E_EXECUTION_RECEIPT.json.*

  # Resolved once, here: these files may derive a value from the shell that reads
  # them. The stages are handed the result, so what they start is what gets removed.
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
  export ODP_E2E_PROJECT="${ODP_E2E_PROJECT:-oday-plus-e2e}"
  export ODP_E2E_WEB_PORT="${ODP_E2E_WEB_PORT:-3100}"
  export ODP_E2E_API_PORT="${ODP_E2E_API_PORT:-8099}"
  export ODP_E2E_SOURCE_STUB_PORT="${ODP_E2E_SOURCE_STUB_PORT:-8077}"
  export ODP_E2E_DIAGNOSTICS_DIR="${ODP_E2E_DIAGNOSTICS_DIR:-.odp_data/e2e-diagnostics}"
fi

PROJECT="${ODP_E2E_PROJECT:?Resolved by the supervising runner}"
WEB_PORT="${ODP_E2E_WEB_PORT:?Resolved by the supervising runner}"
API_PORT="${ODP_E2E_API_PORT:?Resolved by the supervising runner}"
SOURCE_STUB_PORT="${ODP_E2E_SOURCE_STUB_PORT:?Resolved by the supervising runner}"
DIAGNOSTICS_DIR="${ODP_E2E_DIAGNOSTICS_DIR:?Resolved by the supervising runner}"
export ODP_SCORE_BROWSER_API_URL="http://127.0.0.1:${ODP_SCORE_BROWSER_API_PORT:-38299}"
export ODP_SCORE_BROWSER_WEB_URL="http://127.0.0.1:${ODP_SCORE_BROWSER_WEB_PORT:-38300}"
export ODP_SCORE_BROWSER_CONTROL_KEY="synthetic-browser-control-20261013-local-only"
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
  local code=$?
  trap - EXIT
  rm -f "$PRODUCT_RECEIPT" "$EVIDENCE_DIR"/.*PRODUCT_E2E_EXECUTION_RECEIPT.json.* || true
  rm -rf "${ODP_E2E_PACKET_DIR:-}" "${ODP_E2E_RUN_DIR:-}" || true
  exit "$code"
}

save_log() {
  local file="$DIAGNOSTICS_DIR/$1"
  shift
  "$@" >"$file" 2>&1
}

supervise() {
  # ``status`` is the first nonzero exit of this execution, whatever fails later.
  local status=0 runner_exit=0 cleanup_exit=0 stages_pid="" stages="" kept="" raw started_at staged
  local stopped=0 code

  first_failure() {
    if [[ "$status" -eq 0 && "$1" -ne 0 ]]; then
      status="$1"
    fi
  }
  # A step that follows the stages: its error never hides an earlier one, and
  # alone it fails the run too.
  after_stages() {
    local code=0
    "$@" || code=$?
    if [[ "$code" -ne 0 ]]; then
      printf 'Exit %s after the stages: %s\n' "$code" "$*" >&2 || true
      if [[ "$cleanup_exit" -eq 0 ]]; then
        cleanup_exit="$code"
      fi
      first_failure "$code"
    fi
  }
  # A stop is only noted here and passed on to the stages. What it means for the exit
  # code is decided once, at the end: it never replaces a result that is there.
  on_stop() {
    if [[ "$stopped" -eq 0 ]]; then
      stopped="$1"
    fi
    if [[ -n "$stages_pid" ]]; then
      kill -INT -- "-$stages_pid" 2>/dev/null || true
    fi
  }

  ODP_E2E_PACKET_DIR=""
  ODP_E2E_RUN_DIR=""
  trap discard_run EXIT
  mkdir -p "$DIAGNOSTICS_DIR"
  # An earlier run's native outcome must not survive any exit of this one.
  rm -f "$NATIVE_WORKER_FAILURE_FILE" "$NATIVE_VERIFICATION_FILE"

  ODP_E2E_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ODP_E2E_RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/odp-product-e2e.XXXXXX")"
  mkdir -p "$ROOT_DIR/.odp_data"
  ODP_E2E_PACKET_DIR="$(mktemp -d "$ROOT_DIR/.odp_data/product-e2e-packet.XXXXXX")"
  export ODP_E2E_RUN_DIR ODP_E2E_PACKET_DIR ODP_E2E_RUN_ID

  trap 'on_stop 130' INT
  trap 'on_stop 143' TERM
  trap 'on_stop 129' HUP

  # Job control gives the stages their own process group, so stopping them also
  # stops the browser and pytest below them and lets those clean up.
  set -m
  bash "$ROOT_DIR/delivery_toolchain/e2e/run_product_e2e.sh" --stages </dev/null &
  stages_pid=$!
  set +m
  # A stop that came before their process id was known could not be passed on then.
  if [[ "$stopped" -ne 0 ]]; then
    kill -INT -- "-$stages_pid" 2>/dev/null || true
  fi
  wait "$stages_pid" || true
  # A trapped signal ends that wait early; the stages may still be stopping.
  while kill -0 "$stages_pid" 2>/dev/null; do
    wait "$stages_pid" || true
  done
  wait "$stages_pid" || runner_exit=$?
  if [[ -s "$ODP_E2E_RUN_DIR/stages" ]]; then
    # An unreadable record completes no run: the writer below needs every stage.
    stages="$(<"$ODP_E2E_RUN_DIR/stages")" || true
  fi
  # The record ends at its first gap, so a failure in it is the first one, also of
  # stages that were killed. Otherwise it is their exit: they return their own first
  # failure, and 0 when a stop found none. Only stages that were stopped before they
  # opened their payload, and so before they could answer, have no result at all.
  while IFS='=' read -r _ code; do
    first_failure "${code:-0}"
  done <<<"$stages"
  if [[ "$stopped" -eq 0 || -e "$ODP_E2E_RUN_DIR/playwright-payload.json" ]]; then
    first_failure "$runner_exit"
  fi
  # Whatever the stages left behind must not write into the evidence any more.
  kill -TERM -- "-$stages_pid" 2>/dev/null || true
  stages_pid=""

  if [[ -e "$ODP_E2E_RUN_DIR/compose-started" ]]; then
    # Startup, fixture seeding and readiness failures must retain their logs
    # before disposable volumes and containers disappear.
    after_stages save_log compose-ps.txt "${COMPOSE[@]}" ps
    after_stages save_log compose-tail.log "${COMPOSE[@]}" logs --no-color --tail=200
    after_stages save_log score-postgres-tail.log "${COMPOSE[@]}" logs --no-color --tail=200 score-postgres
    if [[ "${ODP_E2E_KEEP_STACK:-0}" == "1" ]]; then
      kept=" (stack kept)"
    else
      after_stages "${COMPOSE[@]}" down --remove-orphans --volumes
    fi
  fi
  # The raw results of a failed run are its diagnosis. Without a receipt they
  # prove nothing: only the receipt says that the whole run succeeded.
  for raw in raw_playwright_results.json raw_pytest_results.json; do
    if [[ -e "$ODP_E2E_PACKET_DIR/$raw" ]]; then
      after_stages mv -f "$ODP_E2E_PACKET_DIR/$raw" "$EVIDENCE_DIR/$raw"
    fi
  done
  after_stages rm -rf "$ODP_E2E_RUN_DIR"
  after_stages rm -rf "$ODP_E2E_PACKET_DIR"
  after_stages printf 'Product E2E diagnostics written to %s\n' "$DIAGNOSTICS_DIR"
  after_stages printf 'Runner status: %s runner=%s cleanup=%s%s\n' \
    "${stages//$'\n'/ }" "$runner_exit" "$cleanup_exit" "$kept"

  # The only producer of ``runner_completion``. It states what this process, which
  # still owns the evidence directory, has observed, and nothing a caller can pass.
  # The file is prepared next to its public name, so that publishing is one rename.
  staged="$EVIDENCE_DIR/.PRODUCT_E2E_EXECUTION_RECEIPT.json.$ODP_E2E_RUN_ID"
  if [[ "$status" -eq 0 && "$stopped" -eq 0 && -z "$kept" ]]; then
    "${PYTHON_COMMAND[@]}" - "$staged" "$started_at" "$runner_exit" "$cleanup_exit" "$stages" <<'PY' || first_failure "$?"
import os
import sys
from pathlib import Path

from delivery_toolchain.e2e.generate_product_e2e_receipt import generate_receipt
from delivery_toolchain.e2e.product_e2e_receipt import PRODUCT_ENVIRONMENT

staged, started_at, runner_exit, cleanup_exit, stages = sys.argv[1:]
receipt = generate_receipt(
    Path.cwd(),
    output_path=Path(staged),
    runner_completion={
        "run_id": os.environ["ODP_E2E_RUN_ID"],
        "started_at": started_at,
        "environment": PRODUCT_ENVIRONMENT,
        "stage_exit_codes": {name: int(code) for name, code in (line.split("=") for line in stages.splitlines())},
        "runner_exit_code": int(runner_exit),
        "cleanup_exit_code": int(cleanup_exit),
    },
)
for error in receipt["validation_errors"]:
    print("Receipt refused: " + error, file=sys.stderr)
raise SystemExit(receipt["exit_code"])
PY
  fi

  # The run can be cancelled until this line, and then leaves no receipt. After it
  # signals are ignored and this very process becomes the rename: there is no child
  # that could still publish once the runner is gone, and its exit is the runner's.
  trap '' INT TERM HUP
  # The exit code: the first failure of the stages or of a step after them, and only
  # without one the stop.
  first_failure "$stopped"
  if [[ "$status" -ne 0 || -n "$kept" ]]; then
    printf 'No completion receipt: only a run that ended well and removed its stack has one\n' >&2 || true
    exit "$status"
  fi
  exec mv -fT "$staged" "$PRODUCT_RECEIPT"
}

if [[ "${1:-}" != "--stages" ]]; then
  supervise
fi

# From here on: the stages of one execution, run by the supervisor above.
# Whatever ends them, their exit is the first failure they had. The supervisor stops
# them with INT and knows that it did, so a stop is no failure of theirs and adds none.
failed=0
unrecorded=0
trap 'failed="$((failed ? failed : $?))"; exit "$failed"' EXIT
trap 'exit "$failed"' INT
trap 'exit 143' TERM
PLAYWRIGHT_PAYLOAD="$ODP_E2E_RUN_DIR/playwright-payload.json"
export ODP_E2E_PLAYWRIGHT_EXIT_FILE="$ODP_E2E_RUN_DIR/playwright-exit"
NATIVE_VERIFICATION_RESULT="$ODP_E2E_RUN_DIR/native-verification"
: >"$PLAYWRIGHT_PAYLOAD"

stage_ended() {
  if [[ "$failed" -eq 0 ]]; then
    failed="$2"
  fi
  # A run whose record is incomplete fails, but not in place of a stage or a stop.
  # Nothing is recorded after a gap: a later failure must not look like the first.
  if [[ "$unrecorded" -ne 0 ]] || ! printf '%s=%s\n' "$1" "$2" >>"$ODP_E2E_RUN_DIR/stages"; then
    printf 'Stage %s ended with %s, which could not be recorded\n' "$1" "$2" >&2 || true
    unrecorded=1
  fi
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

exit "$((failed ? failed : unrecorded))"
