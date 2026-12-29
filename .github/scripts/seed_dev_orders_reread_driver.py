"""Dev-only operator tool for the stranded SIMULATED orders runs.

Runbook (dev branch): docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223.
It only sequences what already exists: every reread, settlement and day proof is
one call of ``product_ops.data_platform.backfill``, and whether a run is settled
is read from ``model_ready.order_run_settlements``. Nothing is decided here.

OPERATION:
  offline  verify the pinned plan and order list; no credentials, no connection
  gate     check inputs and that no other orders load is active (GitHub API only)
  check    read-only: source gap of d665b471, plan progress, runbook section 6
  restore  insert the 145 orders deleted from the sample source after d665b471
  reread   run plan steps FROM_STEP..TO_STEP in order (last step: day proofs)

``restore`` and ``reread`` need CONFIRM and all five approval values typed by the
operator; they are checked before any read and never derived or defaulted.
Section 6 is read before and after every write, and any difference fails the job.

Env: RAW_DB_URL, CLOUD_SQL_INSTANCE, ODP_DATA_MONGO_URI, GITHUB_TOKEN,
GITHUB_REPOSITORY, GITHUB_RUN_ID. Secrets are redacted from all output.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

EVIDENCE_DIR = Path("docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223")
# An approval covers this exact plan and list; a changed file needs a new review.
PINNED = {
    "reread-plan.json": "d189ed9c7fcb8311d1881ebe39d3bc9e751067692b16e60415d2e07a391a2001",
    "d665-orders-missing-from-source.json": (
        "c4f37e88ff5aa8943533b06e6f0904ee64c9568077089c003c297f41e2c7565f"
    ),
}
MERCHANT = "ODP-DEMO-SITESCORE-001"
PROJECTED_RUN = "d665b471-3585-43d1-bf11-b40ffe5d6292"
PROJECTED_RECORDS = 4190
STRANDED_RUNS = (
    "9903ec60-76d5-464c-a939-b1ea1b45dd3b",
    "a6a6ee0e-7a60-42d8-abe3-b4311658496d",
    "4d1e4c36-fa3d-47fa-806c-c932117e5a8b",
    "80c261e1-7dc6-49e8-b42d-6314527d5c56",
    PROJECTED_RUN,
)
APPROVAL_INPUTS = (
    "SETTLEMENT_APPROVED_BY",
    "SETTLEMENT_APPROVED_AT",
    "SETTLEMENT_REASON",
    "SETTLEMENT_EVIDENCE",
    "SETTLEMENT_RECORDED_BY",
)
CONFIRM_PREFIX = "WRITE-DEV-SIMULATED-ORDERS"

# A step must fit one source batch: a cursor idle for longer than 10 minutes
# between batches is dropped by Mongo (that is what stranded d665b471).
BATCH_SIZE = 20_000
# The backfill CLI reads at most this many days in one window, and one day more
# when it settles approved runs: a whole-month step needs that day to recover.
MAX_WINDOW_DAYS, MAX_SETTLEMENT_WINDOW_DAYS = 31, 32
# Observed 1.3-1.8 s per order from GitHub runners. The longest seed job that
# kept its credentials so far ran 4h37m, so no step may be expected to end later.
SECONDS_PER_ROW, STEP_OVERHEAD_SECONDS, BUDGET_SECONDS = 1.8, 180, 270 * 60

STOP_TAG = "seed-dev-orders-reread-stop"
# These share this job's concurrency group, so GitHub keeps them from overlapping.
GROUPED_LOADERS = ("seed-dev-orders-daily.yml", "seed-dev-orders-gapfill.yml")
# These do not: other orders loaders, and the Forecast inventory whose heavy
# view queries must not compete with this job for the 1 vCPU dev database.
UNGROUPED_LOADERS = (
    "seed-dev-orders-history-chunks.yml",
    "seed-dev-orders.yml",
    "seed-dev-data.yml",
    "seed-dev-sitescore-tenant.yml",
    "seed-dev-forecast-train.yml",
)
OWN_WORKFLOW = "seed-dev-orders-reread.yml"


class Refused(RuntimeError):
    """A precondition or check failed; nothing further may be written."""


# --------------------------------------------------------------------------- output


def _secrets() -> list[str]:
    found: set[str] = set()
    for name in ("RAW_DB_URL", "ODP_DATA_MONGO_URI", "ODP_DATA_POSTGRES_DSN", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        found.add(value)
        password = urllib.parse.urlparse(value).password if "://" in value else None
        if password:
            plain = urllib.parse.unquote(password)
            found |= {password, plain, urllib.parse.quote(plain, safe="")}
    return sorted(found, key=len, reverse=True)


def redact(text: str) -> str:
    for secret in _secrets():
        text = text.replace(secret, "***")
    return re.sub(r"\b(postgres(?:ql)?|mongodb(?:\+srv)?)://[^\s'\"]+", r"\1://***", text)


class _RedactedStream:
    """Also covers dlt and driver messages that do not go through say()."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        self._stream.write(redact(text))
        return len(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def say(label: str, **values: Any) -> None:
    detail = json.dumps(values, ensure_ascii=False, default=str) if values else ""
    print(redact(f"{label} {detail}".rstrip()), flush=True)


# --------------------------------------------------------------------- pinned inputs


def _pinned(name: str) -> dict[str, Any]:
    payload = (EVIDENCE_DIR / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != PINNED[name]:
        raise Refused(f"{name} is not the reviewed version")
    return json.loads(payload)


def missing_orders() -> list[str]:
    document = _pinned("d665-orders-missing-from-source.json")
    if document["run_id"] != PROJECTED_RUN:
        raise Refused("The order list belongs to another run")
    return document["source_ids"]


@dataclass(frozen=True)
class Step:
    number: int
    kind: str  # reread | approved_settlement | daily_proof
    start: datetime
    end: datetime
    settles: tuple[str, ...] = ()
    max_days: int = MAX_WINDOW_DAYS  # longest window a recovery of this step may read

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    @property
    def whole_month(self) -> bool:
        """Its own window is the longest ordinary one; a recovery may read a day more."""
        return self.kind == "approved_settlement" and self.days >= MAX_WINDOW_DAYS


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def load_plan() -> list[Step]:
    document = _pinned("reread-plan.json")
    windows = [(_utc(raw["start"]), _utc(raw["end"])) for raw in document["steps"]]
    steps = []
    for raw, (start, end) in zip(document["steps"], windows, strict=True):
        step = Step(raw["step"], raw["kind"], start, end, tuple(raw["settles"]))
        # A recovery never reads the window of another step.
        steps.append(replace(step, max_days=min([
            MAX_SETTLEMENT_WINDOW_DAYS if step.whole_month else MAX_WINDOW_DAYS,
            *((other - start).days - 1 for first, other in windows if first == start and other > end),
        ])))
    if [step.number for step in steps] != list(range(1, len(steps) + 1)):
        raise Refused("The plan steps are not consecutive")
    proof = next(raw for raw in document["day_proofs"] if raw["kind"] == "daily_proof")
    start, end = _utc(proof["start"]), _utc(proof["end"])
    return [*steps, Step(len(steps) + 1, "daily_proof", start, end, max_days=1)]


# ------------------------------------------------------------------- operator inputs


def _input(name: str) -> str:
    return os.environ.get(name, "").strip()


def step_range(plan: list[Step]) -> tuple[int, int]:
    first, last = _input("FROM_STEP"), _input("TO_STEP")
    if not (first.isdigit() and last.isdigit() and 1 <= int(first) <= int(last) <= len(plan)):
        raise Refused(f"FROM_STEP and TO_STEP must name plan steps 1..{len(plan)}")
    return int(first), int(last)


def recover_runs() -> list[str]:
    """The cut-off rereads the approval names, separated by commas."""
    return [run.strip() for run in _input("RECOVER_RUN_ID").split(",") if run.strip()]


def require_settlement_support() -> None:
    """The dev code in this tree must be able to recover every step."""
    from product_ops.data_platform import backfill

    runs = ["first", "second"]  # only parsed
    parsed = backfill.build_parser().parse_args([f"--settle-run={run}" for run in runs])
    lacking = [] if parsed.settle_run == runs else ["a repeated --settle-run"]
    if getattr(backfill, "MAX_SETTLEMENT_PARTITION_DAYS", 0) < MAX_SETTLEMENT_WINDOW_DAYS:
        lacking.append(f"a {MAX_SETTLEMENT_WINDOW_DAYS}-day settlement window")
    if lacking:
        raise Refused(
            f"the dev code in this tree does not support {' or '.join(lacking)}, so a cut-off "
            "step could not be recovered; use dev code that contains 1ac2940012"
        )


def write_approval(operation: str, plan: list[Step]) -> None:
    """Validate everything a write needs, before any connection is opened."""
    from apps.data_platform.contracts import OrderRunSettlementApproval

    absent = [name for name in APPROVAL_INPUTS if not _input(name)]
    if absent:
        raise Refused(f"missing approval inputs: {', '.join(absent)}")
    scope = operation
    if operation == "reread":
        first, last = step_range(plan)
        scope = f"reread {first}-{last}"
        if recover_runs() and first != last:
            raise Refused("RECOVER_RUN_ID needs exactly one step")
        require_settlement_support()
    if _input("CONFIRM") != f"{CONFIRM_PREFIX} {scope}":
        raise Refused(f"CONFIRM must be exactly: {CONFIRM_PREFIX} {scope}")
    evidence = urllib.parse.urlparse(_input("SETTLEMENT_EVIDENCE"))
    if evidence.scheme != "https" or not evidence.netloc:
        raise Refused("SETTLEMENT_EVIDENCE must be an https URL")
    try:
        approved_at = datetime.fromisoformat(_input("SETTLEMENT_APPROVED_AT").replace("Z", "+00:00"))
        # The CLI reads a time without an offset as UTC; here it must be explicit.
        for run in recover_runs() or [PROJECTED_RUN]:
            OrderRunSettlementApproval(
                run_id=run,
                reason=_input("SETTLEMENT_REASON"),
                evidence_ref=_input("SETTLEMENT_EVIDENCE"),
                approved_by=_input("SETTLEMENT_APPROVED_BY"),
                approved_at=approved_at,
                recorded_by=_input("SETTLEMENT_RECORDED_BY"),
            )
    except ValueError as exc:
        raise Refused(f"invalid approval: {exc}") from exc
    if approved_at > datetime.now(UTC):
        raise Refused("SETTLEMENT_APPROVED_AT is in the future")


# ---------------------------------------------------------------- other jobs (GitHub)


def _github(path: str) -> Any:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 -- fixed https host
        return json.load(response)


def active_runs(workflows: Iterable[str]) -> list[str]:
    own = os.environ.get("GITHUB_RUN_ID", "")
    return [
        f"{workflow} run {run['id']} ({run['status']})"
        for workflow in workflows
        for run in _github(f"actions/workflows/{workflow}/runs?per_page=30")["workflow_runs"]
        if run["status"] != "completed" and str(run["id"]) != own
    ]


def stop_requested() -> bool:
    refs = _github(f"git/matching-refs/tags/{STOP_TAG}")
    return any(ref["ref"] == f"refs/tags/{STOP_TAG}" for ref in refs)


def gate(operation: str) -> None:
    """Run before the job joins the daily feed's concurrency group.

    A group keeps one pending entry, and a newer one cancels it. Joining while a
    daily feed waits would drop that feed, so nothing else may be active here.
    """
    if operation in {"restore", "reread"}:
        write_approval(operation, load_plan())
    elif operation != "check":
        raise Refused(f"unknown operation {operation!r}")
    busy = active_runs((*GROUPED_LOADERS, *UNGROUPED_LOADERS, OWN_WORKFLOW))
    if busy:
        raise Refused(f"other jobs are active, retry when they are done: {busy}")
    if stop_requested():
        raise Refused(f"the stop tag {STOP_TAG} is set; delete it to continue")
    say("GATE OK", operation=operation)


# --------------------------------------------------------------- section 6 of the runbook


@dataclass(frozen=True)
class State:
    runs: dict[str, dict[str, Any]]
    settled: frozenset[str]
    proven: frozenset[tuple[datetime, datetime]]
    originals: dict[str, str]
    clocks: dict[str, tuple[Any, ...]]
    approvals: dict[tuple[str, str], tuple[Any, ...]]

    @property
    def unsettled(self) -> list[str]:
        return [run for run in self.runs if run not in self.settled]


# The settlement view lets any later reread account for a FAILED run that read,
# projected, and quarantined nothing and finished cleanly (started_at <= finished_at).
# Every other unsuccessful run needs an approval.
EMPTY_FAILURE_SQL = (
    "run.status = 'FAILED' AND run.processed_count = 0 AND run.valid_loaded = 0 "
    "AND run.quarantined_count = 0 AND run.finished_at IS NOT NULL "
    "AND run.started_at <= run.finished_at "
    "AND NOT EXISTS ("
    "SELECT 1 FROM data_plane.canonical_lineage AS lineage WHERE lineage.run_id = run.run_id) "
    "AND NOT EXISTS ("
    "SELECT 1 FROM data_plane.quarantined_records AS quarantine WHERE quarantine.run_id = run.run_id)"
)
RUN_COLUMNS = (
    "run.run_id::text, run.status, run.partition_key, run.window_start, run.window_end, "
    f"run.started_at, run.status <> 'SUCCEEDED' AND ({EMPTY_FAILURE_SQL}) IS NOT TRUE"
)
APPROVAL_COLUMNS = (
    "run_id::text, completion_run_id::text, run_status, reason, evidence_ref, approved_by, "
    "approved_at, recorded_by, recorded_at, revoked_at"
)


def _connect() -> Any:
    import psycopg

    return psycopg.connect(os.environ["ODP_DATA_POSTGRES_DSN"], connect_timeout=30)


def order_clocks(connection: Any) -> dict[str, tuple[Any, ...]]:
    return {row[0]: row[1:] for row in connection.execute(
        "SELECT transaction_id::text, observation_time, ingested_at FROM core.transactions"
    ).fetchall()}


def read_state(connect: Callable[[], Any]) -> State:
    """One consistent read-only snapshot; the settlement view is evaluated once."""
    with connect() as connection, connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

        def rows(sql: str, *params: Any) -> list[tuple[Any, ...]]:
            return connection.execute(sql, params or None).fetchall()

        if rows("SELECT to_regclass('model_ready.order_run_settlement_approvals')")[0][0] is None:
            raise Refused("the settlement view is not installed; do runbook section 5 B first")
        names = ("run_id", "status", "partition_key", "window_start", "window_end", "started_at",
                 "needs_approval")
        runs = {row[0]: dict(zip(names, row, strict=True)) for row in rows(
            f"SELECT {RUN_COLUMNS} FROM data_plane.ingestion_runs AS run "  # nosec B608 -- constants
            "WHERE source_kind = 'orders' ORDER BY started_at, run_id"
        )}
        settlements = rows(
            "SELECT DISTINCT run_id::text, run_id = eof_run_id, window_start, window_end "
            "FROM model_ready.order_run_settlements"
        )
        originals = {row[0]: hashlib.sha256(row[1].encode()).hexdigest() for row in rows(
            "SELECT run_id::text, to_jsonb(run)::text FROM data_plane.ingestion_runs AS run "
            "WHERE run_id = ANY(%s::uuid[]) ORDER BY 1", list(STRANDED_RUNS),
        )}
        clocks = order_clocks(connection)
        approvals = {row[:2]: row[2:] for row in rows(
            f"SELECT {APPROVAL_COLUMNS} FROM "  # nosec B608 -- constants
            "model_ready.order_run_settlement_approvals ORDER BY recorded_at"
        )}
    return State(
        runs=runs,
        settled=frozenset(row[0] for row in settlements),
        proven=frozenset((row[2], row[3]) for row in settlements if row[1]),
        originals=originals,
        clocks=clocks,
        approvals=approvals,
    )


def report(moment: str, state: State) -> None:
    say(f"SECTION6 {moment} unsettled", count=len(state.unsettled), runs=[
        [run, state.runs[run]["status"], state.runs[run]["partition_key"]]
        for run in state.unsettled
    ])
    say(f"SECTION6 {moment} original_runs", rows=[
        [run, state.runs.get(run, {}).get("status"), digest]
        for run, digest in state.originals.items()
    ])
    clocks = hashlib.sha256(repr(sorted(state.clocks.items())).encode()).hexdigest()
    say(f"SECTION6 {moment} order_clocks", orders=len(state.clocks), sha256=clocks)
    say(f"SECTION6 {moment} approvals", rows=[[*key, *row] for key, row in state.approvals.items()])


def differences(
    before: State, after: State, *, targets: Iterable[str] = (), approved: Iterable[str] = ()
) -> dict[str, list[Any]]:
    """Everything that must be empty after a write."""
    added = [key for key in after.approvals if key not in before.approvals]
    return {
        "new_unsettled_runs": [run for run in after.unsettled if run not in before.unsettled],
        "targets_still_unsettled": [run for run in targets if run not in after.settled],
        "original_runs_changed": [
            run for run in STRANDED_RUNS if before.originals.get(run) != after.originals.get(run)
        ],
        "order_clocks_changed": [
            order for order, clock in before.clocks.items() if after.clocks.get(order) != clock
        ],
        "approvals_changed": [
            key for key, row in before.approvals.items() if after.approvals.get(key) != row
        ] + ([] if sorted(run for run, _ in added) == sorted(approved) else
             [["unexpected new approvals", added]]),
    }


def verify(
    label: str, before: State, after: State, *, targets: Iterable[str] = (), approved: Iterable[str] = ()
) -> bool:
    report(f"after {label}", after)
    found = differences(before, after, targets=targets, approved=approved)
    say(f"SECTION6 diff {label}", **{
        name: {"count": len(values), "first": values[:5]} for name, values in found.items()
    })
    return not any(found.values())


# --------------------------------------------------------------- tool 1: source orders


@dataclass(frozen=True)
class SourceGap:
    missing: list[str]
    documents: dict[str, dict[str, Any]]  # missing order -> verified source document
    different: list[str]  # present in the source with other content


def _source() -> Any:
    from apps.data_platform.config import DataPlaneConfig
    from apps.data_platform.source import MongoSource

    return MongoSource(DataPlaneConfig.from_env())


def _identity(document: dict[str, Any]) -> tuple[str, str]:
    """The reader's own content address of an order document."""
    from apps.data_platform.contracts import SourceKind
    from apps.data_platform.source import envelope_for_document

    envelope = envelope_for_document(
        SourceKind.ORDERS, document, run_id=PROJECTED_RUN, observed_at=datetime.now(UTC)
    )
    return envelope.source_snapshot_id, envelope.content_sha256


def _source_document(row: tuple[Any, ...]) -> dict[str, Any]:
    """Rebuild one deleted order from its raw row, or refuse."""
    from apps.data_platform.serialization import parse_datetime

    order, snapshot, content, _tenant, raw_content, stored = row
    if stored is None:
        raise Refused(f"{order} has no raw row to restore from")
    document = dict(json.loads(stored) if isinstance(stored, str) else stored)
    owner = (document.get("merchant") or {}).get("_id")
    place = str((document.get("place") or {}).get("_id"))
    if (
        owner != MERCHANT
        or not place.startswith(f"{MERCHANT}-STORE-")
        or document.get("_id") != order
        or not order.startswith(f"{place}-ORD-")
    ):
        raise Refused(f"{order} does not belong to the simulated merchant {MERCHANT}")
    for name in ("createdAt", "updatedAt"):
        document[name] = parse_datetime(document.get(name), field_name=name)
    if raw_content != content or _identity(document) != (snapshot, content):
        raise Refused(f"{order} does not reproduce its recorded content_sha256; nothing written")
    return document


def source_gap(connect: Callable[[], Any], source: Any) -> SourceGap:
    from apps.data_platform.contracts import SourceKind
    from apps.data_platform.identifiers import tenant_id_for_merchant
    from apps.data_platform.source import SOURCE_PROJECTIONS

    with connect() as connection, connection.transaction():
        connection.execute("SET TRANSACTION READ ONLY")
        rows = connection.execute(
            "SELECT l.source_id, l.source_snapshot_id::text, l.content_sha256, l.tenant_id::text, "
            "r.content_sha256, r.source_document FROM data_plane.canonical_lineage AS l "
            "LEFT JOIN fongniao_raw.raw_orders AS r "
            "ON r.source_snapshot_id::text = l.source_snapshot_id::text "
            "WHERE l.run_id = %s ORDER BY 1", (PROJECTED_RUN,),
        ).fetchall()
    recorded = {row[0]: row for row in rows}
    if len(rows) != PROJECTED_RECORDS or len(recorded) != len(rows):
        raise Refused(f"run {PROJECTED_RUN} projected {len(rows)} records, not {PROJECTED_RECORDS}")
    if {row[3] for row in rows} != {str(tenant_id_for_merchant(MERCHANT))}:
        raise Refused(f"run {PROJECTED_RUN} projected orders of another tenant")
    orders = source.database[SourceKind.ORDERS.value]
    present = {
        document["_id"]: _identity(document)
        for document in orders.find(
            {"_id": {"$in": list(recorded)}}, SOURCE_PROJECTIONS[SourceKind.ORDERS]
        )
    }
    missing = [order for order in recorded if order not in present]
    return SourceGap(
        missing=missing,
        documents={order: _source_document(recorded[order]) for order in missing},
        different=[
            order for order, identity in present.items() if identity != tuple(recorded[order][1:3])
        ],
    )


def reviewed_gap(gap: SourceGap) -> bool:
    """True if exactly the reviewed orders are missing, False if none are."""
    expected = missing_orders()
    say("SOURCE GAP", missing=len(gap.missing), expected=len(expected),
        different_content=len(gap.different), source_ids=gap.missing)
    if gap.different:
        raise Refused(f"{len(gap.different)} source orders differ from the run: {gap.different[:5]}")
    if not gap.missing:
        return False
    if sorted(gap.missing) != sorted(expected):
        raise Refused(
            f"the missing orders are not the reviewed list: {len(gap.missing)} missing, "
            f"unlisted {sorted(set(gap.missing) - set(expected))[:5]}, "
            f"listed but present {sorted(set(expected) - set(gap.missing))[:5]}"
        )
    return True


def restore(connect: Callable[[], Any], source: Any) -> str:
    before = read_state(connect)
    refuse_running_loads(before)
    report("before restore", before)
    gap = source_gap(connect, source)
    if not reviewed_gap(gap):
        return "RESULT: OK (already restored; nothing written)"
    documents = list(gap.documents.values())
    orders = source.database["orders"]
    # One transaction of plain inserts: an existing _id aborts all of them, so
    # an order is never overwritten and the list is never half restored.
    with source.database.client.start_session() as session:
        session.with_transaction(
            lambda active: orders.insert_many(documents, ordered=True, session=active)
        )
    say("SOURCE INSERTED", orders=len(documents), merchant=MERCHANT, data_label="SIMULATED")
    if reviewed_gap(source_gap(connect, source)):
        raise Refused("the restored orders cannot be read back")
    if not verify("restore", before, read_state(connect)):
        raise Refused("section 6 differs after the restore")
    return f"RESULT: OK (restored {len(documents)} orders and read them back)"


# ------------------------------------------------------------------ tool 2: the plan


def refuse_running_loads(state: State) -> None:
    recent = datetime.now(UTC) - timedelta(hours=24)
    running = [
        run for run, row in state.runs.items()
        if row["status"] == "RUNNING" and row["started_at"] > recent
    ]
    if running:
        raise Refused(f"orders runs started in the last 24 hours are still RUNNING: {running}")


def targets_of(step: Step, state: State) -> list[str]:
    if step.kind == "approved_settlement":
        return list(step.settles)
    # Plain steps name the labels of runs recorded without a window.
    return [
        run for run, row in state.runs.items()
        if row["window_start"] is None and row["partition_key"] in step.settles
    ]


def proof_days(step: Step) -> list[tuple[datetime, datetime]]:
    return [
        (step.start + timedelta(days=offset), step.start + timedelta(days=offset + 1))
        for offset in range(step.days)
    ]


def windows_of(step: Step) -> list[tuple[datetime, datetime]]:
    """Every window a reread of this step can have; a recovery may read one day more."""
    if step.kind == "daily_proof":
        return proof_days(step)
    return [
        (step.start, step.start + timedelta(days=days))
        for days in (step.days, step.days + 1) if days <= step.max_days
    ]


def cut_off(step: Step, state: State) -> list[str]:
    """Earlier rereads of this step that only an approved recovery can settle."""
    windows, targets = windows_of(step), targets_of(step, state)
    return [
        run for run, row in state.runs.items()
        if row["needs_approval"] and run not in state.settled and run not in targets
        and (row["window_start"], row["window_end"]) in windows
    ]


def is_complete(step: Step, state: State) -> bool:
    if step.kind == "daily_proof":
        return all(day in state.proven for day in proof_days(step))
    if cut_off(step, state) or not set(targets_of(step, state)) <= state.settled:
        return False
    return step.kind == "approved_settlement" or any(
        window in state.proven for window in windows_of(step)
    )


@dataclass(frozen=True)
class Write:
    """One backfill CLI call."""

    label: str
    start: datetime
    end: datetime
    partition_days: int
    targets: tuple[str, ...] = ()
    settle: tuple[str, ...] = ()

    def argv(self) -> list[str]:
        days = (self.end - self.start).days
        arguments = [
            "--kind", "orders", "--no-resume",
            "--start", self.start.isoformat(), "--end", self.end.isoformat(),
            "--partition-days", str(self.partition_days),
            "--max-partitions", str(days // self.partition_days),
        ]
        if self.settle:
            arguments += [
                *(option for run in self.settle for option in ("--settle-run", run)),
                "--settlement-reason", _input("SETTLEMENT_REASON"),
                "--settlement-evidence", _input("SETTLEMENT_EVIDENCE"),
                "--settlement-approved-by", _input("SETTLEMENT_APPROVED_BY"),
                "--settlement-approved-at", _input("SETTLEMENT_APPROVED_AT"),
                "--settlement-recorded-by", _input("SETTLEMENT_RECORDED_BY"),
            ]
        return arguments


def _vetoes(row: dict[str, Any], start: datetime, end: datetime) -> bool:
    """Whether this run keeps a reread of exactly this window from settling another run."""
    from apps.data_platform.contracts import BackfillWindow

    if row["window_start"] is None:
        window = BackfillWindow(start, end, f"{start.date()}__{end.date()}")
        return row["partition_key"] == window.with_orders_business_day_key().partition_key
    return row["needs_approval"] and (row["window_start"], row["window_end"]) == (start, end)


def settling_writes(
    step: Step, state: State, start: datetime, end: datetime, cut: list[str]
) -> list[Write]:
    """The one or two rereads that settle a window's own run and its cut-off rereads.

    A reread only proves its window by settling every run of exactly that window,
    and an approval only holds for the reread it was given with. So each reread
    lists every such run, also one that an earlier reread settled. A run that is
    alone in its window is settled by that window. Otherwise a window one day
    longer first settles the RUNNING and FAILED rereads, and then the own window
    settles the rest. A finished first reread is not repeated.

    A day proof never reads a longer window: one reread of that day lists every
    cut-off reread of it, however they ended, and settles all of them or none.
    """
    label = f"step {step.number}" + (" recovery" if cut else "")
    targets = tuple(targets_of(step, state))
    original = targets if step.kind == "approved_settlement" else ()
    longer = end + timedelta(days=1)
    own = [*original, *(run for run in cut if state.runs[run]["window_end"] == end)]
    one_reread = len(own) == 1 or step.kind == "daily_proof"
    if not one_reread and (longer - start).days > step.max_days:
        raise Refused(
            f"step {step.number}: a reread was cut off and RECOVER_RUN_ID cannot recover it. "
            f"Settling {', '.join(own)} now takes a {(longer - start).days}-day window and this step "
            f"allows {step.max_days}. Do not retry; stop here and follow runbook section 5"
        )

    def write(until: datetime, settle: Iterable[str]) -> Write:
        settle = tuple(settle)
        if until > datetime.now(UTC):
            raise Refused(f"{label}: its window has not ended yet, retry after {until}")
        others = [
            run for run, row in state.runs.items() if run not in settle and _vetoes(row, start, until)
        ]
        if others:
            raise Refused(f"{label}: other runs of the same window are in the way: {others}")
        # Plain steps also name runs that need no approval.
        return Write(label, start, until, (until - start).days,
                     tuple(dict.fromkeys((*(() if original else targets), *settle))), settle)

    # A failed reconciliation is only settled by the exact content it read. The
    # extra day adds orders that were loaded before, so its own window settles it.
    first = [
        run for run in cut if run not in state.settled and (
            run not in own
            or not one_reread and state.runs[run]["status"] != "RECONCILIATION_FAILED"
        )
    ]
    writes = []
    if first:
        writes.append(write(longer, [run for run in cut if run in first or run not in own]))
    if not set(own) <= state.settled | set(first):
        writes.append(write(end, own))
    return writes


def writes_for(step: Step, state: State) -> list[Write]:
    """The step's reread, or the rereads that recover it after a cut-off.

    The operator must name exactly the cut-off rereads that will be listed;
    a run is never added to an approval on their behalf.
    """
    label = f"step {step.number}"
    targets = tuple(targets_of(step, state))
    approved = step.kind == "approved_settlement"
    if approved and not set(targets) <= set(state.runs):
        raise Refused(f"{label}: run {targets} is not recorded in this database")
    windows = [(step.start, step.end)]
    if step.kind == "daily_proof":
        pending = {state.runs[run]["window_start"] for run in cut_off(step, state)}
        windows = [day for day in proof_days(step) if day[0] in pending]
    cut: list[str] = []
    writes: list[Write] = []
    for start, end in windows:
        found = [
            run for run, row in state.runs.items()
            if row["needs_approval"] and run not in targets and row["window_start"] == start
            and (row["window_start"], row["window_end"]) in windows_of(step)
        ]
        cut += found
        # Planned before a run is named, so a dead end is refused up front.
        writes += settling_writes(step, state, start, end, found) if found or approved else []
    named = recover_runs()
    if sorted(named) != sorted(cut):
        unknown = [run for run in named if run not in cut]
        reason = f"{unknown} is not an unsettled cut-off reread of this step" if unknown else (
            "an earlier reread was cut off"
        )
        raise Refused(f"{label}: {reason}" + (f"; set RECOVER_RUN_ID to {','.join(cut)}" if cut else ""))
    recent = datetime.now(UTC) - timedelta(hours=24)
    for run in cut:
        if state.runs[run]["status"] == "RUNNING" and state.runs[run]["started_at"] > recent:
            raise Refused(f"{label}: {run} started less than 24 hours ago")
    if writes:
        return writes
    if cut:
        raise Refused(f"{label}: already complete, nothing is left to recover")
    if step.kind == "daily_proof":
        first = next(day for day in proof_days(step) if day not in state.proven)[0]
        return [Write(label, first, step.end, 1)]
    return [Write(label, step.start, step.end, step.days, targets)]


def count_rows(source: Any, write: Write) -> int:
    from apps.data_platform.contracts import BackfillWindow, SourceKind

    return source.count(SourceKind.ORDERS, BackfillWindow(write.start, write.end, "count"))


@dataclass
class _PendingProjection:
    """One day's judged projection, held open inside its canonical transaction."""

    stack: ExitStack
    partition_key: str
    envelopes: tuple[Any, ...]
    valid: tuple[str, ...]
    new_clocks: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    offset: int = 0
    closed: bool = False

    def commit(self) -> None:
        if not self.closed:
            self.closed = True
            self.stack.close()

    def abort(self) -> None:
        if not self.closed:
            self.closed = True
            self.stack.__exit__(RuntimeError, RuntimeError("aborted"), None)


@contextmanager
def judged_read(
    connect: Callable[[], Any],
    write: Write,
    baseline_clocks: Mapping[str, tuple[Any, ...]],
) -> Iterator[None]:
    """Hold one guarded canonical transaction from judgment through raw load to commit.

    Changing a stored order advances its clock, whatever the settlement decides
    later. A rolled-back rehearsal releases its locks before the raw load and
    the pipeline's own projection, so a concurrent writer can alter a stored
    order in between. Instead, for every step 58 (``daily_proof``) read, the
    call's own read is taken to its end, window runs are re-checked against the
    settlement view's empty-failure rule (including quarantined-only FAILED
    runs that appeared after planning or source read), and non-empty reads are
    projected once inside a single canonical transaction that locks every
    existing order row (FOR SHARE, strictly after the store's advisory locks).
    Baseline identity and ``(observation_time, ingested_at)`` clocks from
    ``state.clocks`` are verified immediately after ``FOR SHARE`` and before
    calling ``store._upsert_transaction``: missing baseline rows, baseline
    clock mismatches, and unexpected concurrent inserts are all refused before
    any write, raw load, approval, or settlement. ``store._upsert_transaction``
    returning ``True`` is accepted only when the key was absent at baseline as
    well; if the store returns ``False`` (concurrent same-key insert) or does
    not return a boolean insert result (e.g. older dev store without PR #2211),
    or if any stored order row changes or any order would be quarantined, that
    transaction is rolled back before any raw load. Otherwise the row locks,
    advisory locks, and write locks on newly inserted keys stay held across
    the raw load until the pipeline's final apply_batch matches the judged
    envelopes and commits the transaction (or any abort rolls it back).
    """
    from apps.data_platform.config import DataPlaneConfig
    from apps.data_platform.contracts import ProjectionBatchResult, SourceKind
    from apps.data_platform.source import MongoSource
    from apps.data_platform.store import PsycopgCanonicalStore

    read = MongoSource.iter_envelopes
    real_apply_batch = PsycopgCanonicalStore.apply_batch
    owner_thread = threading.get_ident()
    known_clocks = {str(tx_id).lower(): clock for tx_id, clock in baseline_clocks.items()}
    pending: _PendingProjection | None = None

    def project_and_lock(
        envelopes: list[Any], window: Any, run_id: str
    ) -> _PendingProjection | None:
        stack = ExitStack()
        try:
            connection = stack.enter_context(connect())
            stack.enter_context(connection.transaction())
            window_needs_approval = [
                row[0]
                for row in connection.execute(
                    f"SELECT run.run_id::text FROM data_plane.ingestion_runs AS run "  # nosec B608 -- constants
                    "WHERE run.source_kind = 'orders' AND run.run_id <> %s::uuid "
                    "AND ((run.window_start = %s AND run.window_end = %s) "
                    "OR (run.window_start IS NULL AND run.partition_key = %s)) "
                    f"AND run.status <> 'SUCCEEDED' AND ({EMPTY_FAILURE_SQL}) IS NOT TRUE "
                    + (
                        ""
                        if write.settle
                        else "AND NOT EXISTS ("
                        "SELECT 1 FROM model_ready.order_run_settlements AS settled "
                        "WHERE settled.run_id = run.run_id) "
                    )
                    + "ORDER BY run.started_at, run.run_id",
                    (run_id, window.start, window.end, window.partition_key),
                ).fetchall()
            ]
            unlisted = [run for run in window_needs_approval if run not in write.settle]
            if unlisted:
                raise Refused(
                    f"{write.label}: unlisted runs of this day need approval, "
                    f"nothing loaded: {unlisted}"
                )
            if not envelopes:
                stack.close()
                return None
            partition_key = window.partition_key
            store = PsycopgCanonicalStore(
                DataPlaneConfig.from_env(), connection_factory=lambda: nullcontext(connection)
            )
            before_rows: dict[Any, tuple[Any, ...]] = {}
            new_rows: set[Any] = set()
            upsert = store._upsert_transaction

            def locking_upsert(conn: Any, envelope: Any, projection: Any) -> bool:
                # _guard_deleted has just acquired Level 1 (scope) and Level 2
                # (canonical target) advisory locks; take FOR SHARE strictly after, or
                # rely on store._upsert_transaction's ensured_transaction result when
                # the key was initially missing.
                tx_id = projection.transaction_id
                if tx_id not in before_rows and tx_id not in new_rows:
                    baseline_clock = known_clocks.get(str(tx_id).lower())
                    row = conn.execute(
                        "SELECT ctid::text, observation_time, ingested_at "
                        "FROM core.transactions WHERE transaction_id = %s FOR SHARE",
                        (tx_id,),
                    ).fetchone()
                    if row is None:
                        if baseline_clock is not None:
                            raise Refused(
                                f"{write.label}: baseline stored order {projection.source_id!r} "
                                "is missing before projection, nothing loaded"
                            )
                        inserted = upsert(conn, envelope, projection)
                        if inserted is False:
                            raise Refused(
                                f"{write.label}: concurrent insert of stored order "
                                f"{projection.source_id!r}, nothing loaded"
                            )
                        if inserted is not True:
                            raise Refused(
                                f"{write.label}: store._upsert_transaction did not return "
                                f"an insert result for {projection.source_id!r}, nothing loaded"
                            )
                        new_rows.add(tx_id)
                        return True
                    if baseline_clock is None:
                        raise Refused(
                            f"{write.label}: concurrent insert of stored order "
                            f"{projection.source_id!r}, nothing loaded"
                        )
                    if (row[1], row[2]) != baseline_clock:
                        raise Refused(
                            f"{write.label}: baseline stored order {projection.source_id!r} "
                            "clock changed before projection, nothing loaded"
                        )
                    before_rows[tx_id] = (row[0], row[1], row[2])
                return bool(upsert(conn, envelope, projection))

            store._upsert_transaction = locking_upsert  # type: ignore[method-assign]
            result = real_apply_batch(
                store, SourceKind.ORDERS, envelopes, partition_key=partition_key
            )
            moved: list[Any] = []
            if before_rows:
                after_rows = {
                    row[0]: (row[1], row[2], row[3])
                    for row in connection.execute(
                        "SELECT transaction_id, ctid::text, observation_time, ingested_at "
                        "FROM core.transactions WHERE transaction_id = ANY(%s::uuid[])",
                        (list(before_rows),),
                    ).fetchall()
                }
                moved = [
                    tx_id for tx_id, prior in before_rows.items()
                    if after_rows.get(tx_id) != prior
                ]
            if moved:
                names = [row[0] for row in connection.execute(
                    "SELECT source_transaction_id FROM core.transactions "
                    "WHERE transaction_id = ANY(%s::uuid[]) ORDER BY 1", (moved,),
                ).fetchall()]
                raise Refused(
                    f"{write.label}: this read would change {len(names)} stored orders, "
                    f"nothing loaded: {names[:5]}"
                )
            if result.quarantine_reason_counts:
                # such a reread settles nothing and then blocks its own window
                raise Refused(
                    f"{write.label}: orders would be quarantined, nothing loaded: "
                    f"{dict(result.quarantine_reason_counts)}"
                )
            if len(result.valid_snapshot_checksums) != len(envelopes):
                raise Refused(
                    f"{write.label}: projection did not account for every order, nothing loaded"
                )
            new_clocks: dict[str, tuple[Any, ...]] = {}
            if new_rows:
                new_clocks = {
                    row[0].lower(): (row[1], row[2])
                    for row in connection.execute(
                        "SELECT transaction_id::text, observation_time, ingested_at "
                        "FROM core.transactions WHERE transaction_id = ANY(%s::uuid[])",
                        (list(new_rows),),
                    ).fetchall()
                }
            return _PendingProjection(
                stack=stack,
                partition_key=partition_key,
                envelopes=tuple(envelopes),
                valid=result.valid_snapshot_checksums,
                new_clocks=new_clocks,
            )
        except BaseException:
            stack.__exit__(*sys.exc_info())
            raise

    def judged(
        self: Any,
        kind: Any,
        window: Any,
        *,
        run_id: str,
        resume_after: str | None,
        limit: int,
    ) -> Iterator[Any]:
        nonlocal pending
        if threading.get_ident() != owner_thread or kind is not SourceKind.ORDERS:
            yield from read(
                self, kind, window, run_id=run_id, resume_after=resume_after, limit=limit
            )
            return
        limit = min(limit, BATCH_SIZE + 1)
        with closing(
            read(self, kind, window, run_id=run_id, resume_after=resume_after, limit=limit)
        ) as source:
            envelopes = list(source)
        if len(envelopes) >= limit:
            raise Refused(
                f"{write.label}: the source has more than {limit - 1} orders, nothing loaded"
            )
        pending = project_and_lock(envelopes, window, run_id)
        say(f"JUDGED {write.label}", orders=len(envelopes), read_to_end=True, changed=0)
        yield from envelopes

    def guarded_apply_batch(
        self: Any,
        source_kind: Any,
        envelopes: Sequence[Any],
        *,
        partition_key: str,
    ) -> Any:
        nonlocal pending
        if threading.get_ident() != owner_thread or pending is None:
            return real_apply_batch(self, source_kind, envelopes, partition_key=partition_key)
        size = len(envelopes)
        expected = pending.envelopes[pending.offset : pending.offset + size]
        actual_keys = [
            (env.source_snapshot_id, env.content_sha256, env.run_id) for env in envelopes
        ]
        expected_keys = [
            (env.source_snapshot_id, env.content_sha256, env.run_id) for env in expected
        ]
        if (
            source_kind is not SourceKind.ORDERS
            or partition_key != pending.partition_key
            or actual_keys != expected_keys
        ):
            active = pending
            pending = None
            active.abort()
            raise Refused(
                f"{write.label}: pipeline batch did not match the judged envelopes; rolled back"
            )
        valid_slice = pending.valid[pending.offset : pending.offset + size]
        pending.offset += size
        if pending.offset == len(pending.envelopes):
            active = pending
            pending = None
            active.commit()
            known_clocks.update(active.new_clocks)
        return ProjectionBatchResult(valid_slice, {})

    MongoSource.iter_envelopes = judged
    PsycopgCanonicalStore.apply_batch = guarded_apply_batch
    try:
        yield
    finally:
        MongoSource.iter_envelopes = read
        PsycopgCanonicalStore.apply_batch = real_apply_batch
        if pending is not None:
            active = pending
            pending = None
            active.abort()


def pause_before(estimate: float, started: float) -> str | None:
    """Between steps is the only place to stop without leaving a failed run."""
    if stop_requested():
        return f"stop tag {STOP_TAG} is set"
    waiting = active_runs(GROUPED_LOADERS)
    if waiting:
        return f"the daily feed is waiting for this job: {waiting}"
    if time.monotonic() - started + estimate > BUDGET_SECONDS:
        return "the next step would not end within this job's time budget"
    return None


def reread(connect: Callable[[], Any], source: Any) -> str:
    from product_ops.data_platform import backfill

    started = time.monotonic()
    plan = load_plan()
    first, last = step_range(plan)
    state = read_state(connect)
    refuse_running_loads(state)
    skipped = [step.number for step in plan[: first - 1] if not is_complete(step, state)]
    if skipped:
        raise Refused(f"earlier steps are not complete, start at step {skipped[0]}")
    for step in plan[first - 1 : last]:
        if is_complete(step, state) and not recover_runs():
            say(f"SKIP step {step.number}", reason="already complete")
            continue
        for write in writes_for(step, state):
            rows = count_rows(source, write)
            if rows > BATCH_SIZE:
                raise Refused(f"{write.label}: {rows} orders exceed one source batch of {BATCH_SIZE}")
            if PROJECTED_RUN in write.settle and reviewed_gap(source_gap(connect, source)):
                raise Refused(f"{write.label}: restore the deleted source orders first")
            busy = active_runs(UNGROUPED_LOADERS)
            if busy:
                raise Refused(f"{write.label}: other jobs are active: {busy}")
            judge = step.kind == "daily_proof"
            pause = pause_before(
                rows * SECONDS_PER_ROW + STEP_OVERHEAD_SECONDS, started
            )
            if pause:
                named = recover_runs()
                again = f"; set RECOVER_RUN_ID to {','.join(named)}" if named else ""
                return f"RESULT: PAUSED next_step={step.number} ({pause}{again})"
            say(f"START {write.label}", kind=step.kind, start=write.start, end=write.end,
                orders=rows, settle=write.settle)
            report(f"before {write.label}", state)
            failure = None
            try:
                with judged_read(connect, write, state.clocks) if judge else nullcontext():
                    code = backfill.main(write.argv())
                failure = None if code == 0 else f"backfill exit code {code}"
            except (Exception, SystemExit) as exc:  # noqa: BLE001 -- reported below, then stops
                failure = f"{type(exc).__name__}: {exc}"
            after = read_state(connect)
            clean = verify(
                write.label, state, after, targets=write.targets,
                approved=write.settle if failure is None else (),
            )
            if failure or not clean:
                say(f"FAILED {write.label}", failure=failure, section6_clean=clean)
                raise Refused(f"{write.label} failed; no later step was started")
            say(f"DONE {write.label}")
            state = after
    remaining = [step.number for step in plan[first - 1 : last] if not is_complete(step, state)]
    if remaining:
        return f"RESULT: PAUSED next_step={remaining[0]} (recovered; run it again without RECOVER_RUN_ID)"
    if last == len(plan):
        with connect() as connection:
            say("GEOGRAPHIC DAYS", first_last_count=connection.execute(
                "SELECT min(partition_date), max(partition_date), count(*) "
                "FROM model_ready.geographic_order_utc_days"
            ).fetchone())
    return f"RESULT: OK (steps {first}-{last} complete)"


def check(connect: Callable[[], Any], source: Any) -> str:
    plan = load_plan()
    state = read_state(connect)
    report("now", state)
    done = [step.number for step in plan if is_complete(step, state)]
    planned = {run for step in plan for run in targets_of(step, state)}
    recorded = {row["partition_key"] for row in state.runs.values()} | set(state.runs)
    say("PLAN", steps=len(plan), complete=done,
        next_step=next((step.number for step in plan if step.number not in done), None),
        unsettled_not_in_plan=[run for run in state.unsettled if run not in planned],
        planned_but_not_recorded=[
            name for step in plan for name in step.settles if name not in recorded
        ])
    try:
        restorable = reviewed_gap(source_gap(connect, source))
    except Refused as exc:
        return f"RESULT: CHECK FAILED (source orders: {exc})"
    return f"RESULT: OK (read-only; source orders {'to restore' if restorable else 'complete'})"


# --------------------------------------------------------------------------- entry


def _configure() -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from seed_dev_orders_daily_driver import _proxy_dsn

    os.environ.update(
        ODP_DATA_ENV="production",
        ODP_DATA_MONGO_DATABASE="fongniao_prod",
        ODP_DATA_POSTGRES_DSN=_proxy_dsn(os.environ["RAW_DB_URL"]),
        ODP_DATA_CLOUD_SQL_PROXY="true",
        ODP_DATA_CLOUD_SQL_INSTANCE=os.environ["CLOUD_SQL_INSTANCE"],
        ODP_DATA_CLOUD_SQL_CONNECTOR_EVIDENCE="cloud-sql-auth-proxy-sidecar",
        ODP_DATA_BATCH_SIZE=str(BATCH_SIZE),
        DO_NOT_TRACK="1",
        DLT__RUNTIME__DLTHUB_TELEMETRY="false",
        # Every connection of this process, including the CLI's and dlt's: stop
        # instead of queueing web queries behind a lock or a runaway statement.
        PGAPPNAME="seed-dev-orders-reread",
        PGOPTIONS=(
            "-c lock_timeout=60s -c statement_timeout=600s "
            "-c max_parallel_workers_per_gather=0 -c jit=off"
        ),
    )


def _interrupt(_signal: int, _frame: Any) -> None:
    # A cancelled job gets SIGINT, then SIGTERM. Raise once, so the pipeline can
    # roll back and record its run as FAILED instead of leaving it RUNNING.
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, signal.SIG_IGN)
    raise KeyboardInterrupt


def run(operation: str) -> str:
    if operation == "offline":
        plan = load_plan()
        return f"RESULT: OK (offline; {len(plan)} steps, {len(missing_orders())} listed orders)"
    if operation == "gate":
        gate(_input("REQUESTED_OPERATION"))
        return "RESULT: OK (gate)"
    if operation not in {"check", "restore", "reread"}:
        raise Refused(f"unknown operation {operation!r}")
    if operation != "check":
        write_approval(operation, load_plan())
        # A restore leaves no database record, so this log line is its audit trail.
        say("APPROVAL", confirm=_input("CONFIRM"), **{
            name.removeprefix("SETTLEMENT_").lower(): _input(name) for name in APPROVAL_INPUTS
        })
    _configure()
    return {"check": check, "restore": restore, "reread": reread}[operation](_connect, _source())


def main() -> int:
    sys.stdout, sys.stderr = _RedactedStream(sys.stdout), _RedactedStream(sys.stderr)
    signal.signal(signal.SIGINT, _interrupt)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        result = run(_input("OPERATION"))
    except KeyboardInterrupt:
        result = "RESULT: CANCELLED (check the last step before resuming)"
    except Refused as exc:
        result = f"RESULT: FAILED ({exc})"
    except Exception as exc:  # noqa: BLE001 -- a traceback could carry connection details
        result = f"RESULT: FAILED ({type(exc).__name__}: {exc})"
    say(result)
    return 0 if result.startswith(("RESULT: OK", "RESULT: PAUSED")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
