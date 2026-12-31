#!/usr/bin/env python3
"""Supervisor-side issuer for signed, durable release leases.

The Supervisor is the only party that can mint a release lease, because it is
the only party that holds the Ed25519 private key. This module is where that
power is constrained: a lease is issued only when the task's declared
dependencies are actually `done` and the staged gate registry already admits the
requested environment for the exact candidate SHA and manifest recorded at that
SHA (EPHEMERAL_STAGING_PRODUCTION_ROLLOUT_PLAN §6.2).

The binding is derived, never asserted. `candidate_sha`, `manifest_digest`, and
`release_id` come from the committed registry and manifest, so a caller cannot
ask for a lease that names a release the repository does not describe. The only
things a caller chooses are which task, which environment, which action, and how
long the lease lives.

Verification lives in `delivery_toolchain/release/release_lease.py` and the
admission entrypoint in `delivery_toolchain/release/check_runtime_admission.py`.
Deployment workflows get the public key and the verifier; they never get this
module's key, so possessing the ability to check a lease never confers the
ability to issue one.

Production is refused here by the gate stage rather than by a special case:
`staging-verified` is the stage whose admission target is `production`, and no
release has reached it. There is no production blue-green path yet, and a lease
that pretended otherwise would be the same shape-only fiction this replaces.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task_archive import (  # noqa: E402
    TERMINAL_OUTCOME_SUPERSEDED,
    archive_correction_path,
    archive_task_path,
    normalize_task_id,
    task_satisfies_dependency,
    terminal_outcome_for,
    validate_archive_correction_record,
)

from delivery_toolchain.e2e.check_release_gate_registry import OPEN_STATUSES  # noqa: E402
from delivery_toolchain.release.check_runtime_admission import (  # noqa: E402
    _receipt_errors,
    registry_admission_errors,
)
from delivery_toolchain.release.release_lease import (  # noqa: E402
    DEFAULT_ACTION,
    DEFAULT_TTL_SECONDS,
    SHA_PATTERN,
    STATE_ISSUED,
    TARGET_ENVIRONMENTS,
    Ed25519PrivateKey,
    LeaseError,
    LeaseIssuanceError,
    LeaseStateStore,
    build_lease,
    load_private_key,
)
from delivery_toolchain.release.release_manifest import load_manifest  # noqa: E402

DEFAULT_STATUS = ROOT / "ai-status.json"
DEFAULT_REGISTRY = ROOT / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
DEFAULT_MANIFEST = ROOT / "docs/evidence/gates/RELEASE_MANIFEST.json"
DEFAULT_STATE_DIR = ROOT / ".orchestrator/state/release-leases"
DEFAULT_ARCHIVE_DIR = ROOT / "ai-task-archive/tasks"

DONE_STATUS = "done"
KNOWN_INCOMPLETE_DEPENDENCY_STATUSES = frozenset({
    "todo",
    "in_progress",
    "review",
    "review_approved",
    "blocked",
    "cancelled",
    "superseded",
})
ISSUER_NAME = ".orchestrator/release_lease.py"
# The one public class for archive evidence that exists but cannot be read. It is
# also the dependency state then, so it never reads as a known incomplete one.
ARCHIVE_UNREADABLE = "release archive evidence cannot be read"


def dependency_errors(
    status: Any,
    task_id: str,
    *,
    archive_dir: Path | None = None,
    confirmed_errors: list[str] | None = None,
    archived_states: dict[str, Any] | None = None,
) -> list[str]:
    """Return why *task_id*'s dependency graph does not authorise a release yet.

    Every id in `depends_on` must resolve to a task that is `done`. A dependency
    that cannot be resolved at all is a blocker, not a pass: an unknown
    dependency is exactly the case where the Supervisor does not know whether
    the prerequisite work happened.
    """

    if not isinstance(status, dict):
        return ["status document must be a JSON object"]
    tasks = status.get("tasks")
    if not isinstance(tasks, list):
        return ["status document has no tasks list"]

    # Key on the identity the Supervisor itself resolves. `normalize_task_id`
    # only strips whitespace, so `odp-a` and `ODP-A` are different tasks at
    # dispatch time; folding case here would let the issuer authorise a
    # release against a dependency the dispatcher can never resolve.
    index = {
        normalize_task_id(task.get("id")): task
        for task in tasks
        if isinstance(task, dict) and task.get("id")
    }
    task = index.get(normalize_task_id(task_id))
    if task is None:
        return [f"task {task_id} is not present in the Supervisor status document"]

    depends_on = task.get("depends_on")
    if depends_on is None:
        depends_on = []
    if not isinstance(depends_on, list):
        return [f"task {task_id} has a malformed depends_on field"]

    errors: list[str] = []
    for raw in depends_on:
        if not isinstance(raw, str):
            errors.append(f"task {task_id} declares a non-string dependency id")
            continue
        dependency_id = raw.strip()
        if not dependency_id:
            errors.append(f"task {task_id} declares an empty dependency id")
            continue
        state = _dependency_state(index, dependency_id, archive_dir, archived_states=archived_states)
        if state is None:
            errors.append(
                f"dependency {dependency_id} of {task_id} cannot be resolved in the status "
                "document or the task archive; refusing to assume it is complete"
            )
        elif state == DONE_STATUS:
            continue
        elif state == ARCHIVE_UNREADABLE:
            errors.append(f"dependency {dependency_id} of {task_id}: {ARCHIVE_UNREADABLE}")
        elif state in KNOWN_INCOMPLETE_DEPENDENCY_STATUSES:
            error = f"dependency {dependency_id} of {task_id} is {state!r}, expected {DONE_STATUS!r}"
            errors.append(error)
            if confirmed_errors is not None:
                confirmed_errors.append(error)
        else:
            errors.append(
                f"dependency {dependency_id} of {task_id} has unrecognized status {state!r}; "
                "refusing to assume its completion state"
            )
    return errors


def _canonical_dependency_state(task: dict[str, Any]) -> str | None:
    """Apply task_archive's canonical dependency rule without coercing bad types."""
    raw_status = task.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return None
    if "terminal_outcome" in task:
        raw_outcome = task.get("terminal_outcome")
        if raw_outcome is not None and not isinstance(raw_outcome, str):
            return None
    if task_satisfies_dependency(task):
        return DONE_STATUS
    normalized = raw_status.strip().lower()
    if normalized == DONE_STATUS and terminal_outcome_for(task) == TERMINAL_OUTCOME_SUPERSEDED:
        return TERMINAL_OUTCOME_SUPERSEDED
    return normalized


def _dependency_state(
    index: dict[str, Any],
    dependency_id: str,
    archive_dir: Path | None,
    *,
    archived_states: dict[str, Any] | None = None,
) -> str | None:
    normalized = normalize_task_id(dependency_id)
    task = index.get(normalized)
    if isinstance(task, dict):
        return _canonical_dependency_state(task)
    if archive_dir is not None:
        state = _archived_dependency_state(archive_dir, dependency_id)
        if archived_states is not None:
            archived_states[normalized] = state
        return state
    if archived_states is not None:
        cached = archived_states.get(normalized)
        return cached.strip().lower() if isinstance(cached, str) and cached.strip() else None
    return None


def _archived_dependency_state(archive_dir: Path, dependency_id: str) -> str | None:
    """Read an archived snapshot and its canonical correction without coercing types."""
    normalized = normalize_task_id(dependency_id)
    path = archive_dir / archive_task_path(dependency_id).name
    corr_path = archive_dir.parent / "corrections" / archive_correction_path(dependency_id).name
    try:
        # Only a missing file means "not archived" or "no correction". Any other
        # failure leaves the outcome unknown, and exists() would hide some of them.
        try:
            snap_bytes = path.read_bytes()
        except FileNotFoundError:
            return None
        archived = json.loads(snap_bytes.decode("utf-8"))
        try:
            correction = corr_path.read_bytes()
        except FileNotFoundError:
            correction = None
        corr_payload = json.loads(correction.decode("utf-8")) if correction is not None else None
    except (OSError, ValueError):
        return ARCHIVE_UNREADABLE
    if not isinstance(archived, dict):
        return None
    if correction is not None:
        if validate_archive_correction_record(corr_payload, normalized, snap_bytes):
            return None
        return "blocked"
    env_outcome = archived.get("terminal_outcome")
    if env_outcome is not None and not isinstance(env_outcome, str):
        return None
    env_norm = env_outcome.strip().lower() if isinstance(env_outcome, str) else ""
    snapshot = archived.get("task")
    if isinstance(snapshot, dict):
        projected = dict(snapshot)
        if "status" not in projected and "terminal_status" in archived:
            projected["status"] = archived["terminal_status"]
        task_outcome = projected.get("terminal_outcome")
        if "terminal_outcome" in projected and task_outcome is not None and not isinstance(task_outcome, str):
            return None
        task_norm = task_outcome.strip().lower() if isinstance(task_outcome, str) else ""
        if env_norm and task_norm and env_norm != task_norm:
            return None
        if env_norm and not task_norm:
            projected["terminal_outcome"] = env_norm
        return _canonical_dependency_state(projected)
    if "terminal_status" in archived:
        projected = {"status": archived["terminal_status"]}
        if env_outcome is not None:
            projected["terminal_outcome"] = env_outcome
        return _canonical_dependency_state(projected)
    return None


def resolve_archived_dependency_states(
    status: Any,
    task_id: str,
    archive_dir: Path | None,
) -> dict[str, str | None]:
    """Pre-read every archived dependency state once for a fixed-order pass."""
    states: dict[str, str | None] = {}
    if archive_dir is None or not isinstance(status, dict):
        return states
    tasks = status.get("tasks")
    if not isinstance(tasks, list):
        return states
    index = {
        normalize_task_id(task.get("id")): task
        for task in tasks
        if isinstance(task, dict) and task.get("id")
    }
    task = index.get(normalize_task_id(task_id))
    if not isinstance(task, dict):
        return states
    depends_on = task.get("depends_on")
    if not isinstance(depends_on, list):
        return states
    for raw in depends_on:
        if not isinstance(raw, str):
            continue
        dep_id = raw.strip()
        if not dep_id:
            continue
        normalized = normalize_task_id(dep_id)
        if normalized not in index and normalized not in states:
            states[normalized] = _archived_dependency_state(archive_dir, dep_id)
    return states


def issuance_errors(
    *,
    status: Any,
    registry: Any,
    manifest: dict[str, Any] | None,
    manifest_errors: list[str],
    task_id: str,
    target_environment: str,
    release_sha: str | None = None,
    archive_dir: Path | None = None,
    root: Path = ROOT,
    confirmed_errors: list[str] | None = None,
    archived_states: dict[str, Any] | None = None,
) -> list[str]:
    """Return every refusal; optionally collect the ones that are confirmed facts.

    A confirmed refusal is a known incomplete dependency, or a registry whose
    every refusal the original document itself proves. The bridge may act on
    those; every other refusal still refuses, but proves nothing.
    """

    errors: list[str] = []
    if not isinstance(target_environment, str) or target_environment not in TARGET_ENVIRONMENTS:
        errors.append(
            f"target_environment {target_environment!r} must be one of {list(TARGET_ENVIRONMENTS)}"
        )
    errors.extend(dependency_errors(
        status,
        task_id,
        archive_dir=archive_dir,
        confirmed_errors=confirmed_errors,
        archived_states=archived_states,
    ))
    errors.extend(manifest_errors)

    candidate_sha = None
    release = registry.get("release") if isinstance(registry, dict) else None
    if isinstance(release, dict):
        candidate = release.get("candidate_sha")
        if isinstance(candidate, str) and SHA_PATTERN.fullmatch(candidate):
            candidate_sha = candidate

    expected_digest = manifest.get("manifest_digest") if manifest and not manifest_errors else None
    release_sha = release_sha or candidate_sha or ""
    registry_errors = registry_admission_errors(
        registry,
        release_sha=release_sha,
        environment=target_environment,
        expected_manifest_digest=expected_digest,
        allowed_environments=TARGET_ENVIRONMENTS,
        root=root,
    )
    errors.extend(registry_errors)
    if confirmed_errors is not None and sorted(registry_errors) == sorted(
        _proven_registry_refusals(registry, target_environment, release_sha)
    ):
        confirmed_errors.extend(registry_errors)
    return errors


def _proven_registry_refusals(registry: Any, environment: str, release_sha: str) -> list[str]:
    """Return the native refusals this unmodified registry proves for *release_sha*.

    Only an explicit no-go and an in-schema open target gate count, and only
    while the registry, that gate and its receipts all name this candidate.
    """
    release = registry.get("release") if isinstance(registry, dict) else None
    if not isinstance(release, dict) or release.get("candidate_sha") != release_sha:
        return []
    proven = ["registry decision is 'no-go', expected 'go'"] if release.get("decision") == "no-go" else []
    gates = registry.get("gates")
    for gate in gates if isinstance(gates, list) else []:
        if not isinstance(gate, dict) or gate.get("admission_target") != environment:
            continue
        status, receipts = gate.get("status"), gate.get("receipts")
        if status not in OPEN_STATUSES or gate.get("release_sha") != release_sha:
            continue
        gate_id = str(gate.get("id") or "unknown-gate")
        proven.append(f"{gate_id} status is {status!r}, which does not clear the gate")
        if isinstance(receipts, list) and all(
            isinstance(receipt, dict) and receipt.get("release_sha") == release_sha for receipt in receipts
        ):
            proven.extend(_receipt_errors(gate, gate_id, release_sha))
    return proven


def issue_release_lease(
    *,
    task_id: str,
    target_environment: str,
    status: Any,
    registry: Any,
    manifest: dict[str, Any] | None,
    manifest_errors: list[str],
    private_key: Ed25519PrivateKey,
    state_store: LeaseStateStore,
    allowed_action: str = DEFAULT_ACTION,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    release_sha: str | None = None,
    archive_dir: Path | None = None,
    issued_at: datetime | None = None,
    root: Path = ROOT,
    request_fingerprint: str | None = None,
    approval_id: str | None = None,
    approval_nonce_digest: str | None = None,
    lineage_recovery: dict[str, Any] | None = None,
    before_write: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Mint a lease and return its complete first durable issuance snapshot.

    The caller must preserve this exact record through readback and cleanup CAS;
    a later read cannot redefine which record this signing operation wrote.
    The CLI exposes only its nested lease, never the state-store envelope.
    """

    errors = issuance_errors(
        status=status,
        registry=registry,
        manifest=manifest,
        manifest_errors=manifest_errors,
        task_id=task_id,
        target_environment=target_environment,
        release_sha=release_sha,
        archive_dir=archive_dir,
        root=root,
    )
    if errors:
        raise LeaseIssuanceError(errors)

    if manifest is None:
        # Unreachable while issuance_errors reports an unloadable manifest, but
        # a silent None here would mint a lease with no artifact identity.
        raise LeaseIssuanceError(["manifest could not be loaded; refusing to issue a lease"])

    lease = build_lease(
        task_id=task_id,
        release_id=str(manifest["release_id"]),
        candidate_sha=str(manifest["candidate_sha"]),
        manifest_digest=str(manifest["manifest_digest"]),
        target_environment=target_environment,
        allowed_action=allowed_action,
        private_key=private_key,
        ttl_seconds=ttl_seconds,
        issued_at=issued_at,
        request_fingerprint=request_fingerprint,
        approval_id=approval_id,
        approval_nonce_digest=approval_nonce_digest,
        lineage_recovery=lineage_recovery,
    )
    return state_store.record_issued(lease, issued_by=ISSUER_NAME, before_write=before_write)


def _load_json(path: Path, label: str) -> tuple[Any, list[str]]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), []
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"cannot read {label} at {path}: {exc}"]


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        type=str,
        default=str(DEFAULT_STATE_DIR),
        help="Supervisor lease state directory or gs://bucket/prefix.",
    )
    parser.add_argument(
        "--private-key-file",
        type=Path,
        default=None,
        help="Ed25519 signing key; defaults to the ODP_RELEASE_LEASE_PRIVATE_KEY env var.",
    )


def _cmd_issue(args: argparse.Namespace) -> int:
    status, status_errors = _load_json(args.status, "Supervisor status document")
    registry, registry_errors = _load_json(args.registry, "release gate registry")
    blockers = status_errors + registry_errors
    if blockers:
        return _print_blocked(blockers)

    candidate_sha = None
    release = registry.get("release") if isinstance(registry, dict) else None
    if isinstance(release, dict):
        candidate = release.get("candidate_sha")
        if isinstance(candidate, str) and SHA_PATTERN.fullmatch(candidate):
            candidate_sha = candidate
    manifest, manifest_errors = load_manifest(
        args.manifest, expected_candidate_sha=candidate_sha
    )

    try:
        private_key = load_private_key(key_path=args.private_key_file)
        state_store = LeaseStateStore(args.state_dir)
        record = issue_release_lease(
            task_id=args.task_id,
            target_environment=args.environment,
            status=status,
            registry=registry,
            manifest=manifest,
            manifest_errors=manifest_errors,
            private_key=private_key,
            state_store=state_store,
            allowed_action=args.action,
            ttl_seconds=args.ttl_seconds,
            release_sha=args.release_sha,
            archive_dir=args.archive_dir,
        )
    except LeaseIssuanceError as exc:
        return _print_blocked(exc.errors)
    except LeaseError as exc:
        return _print_blocked([str(exc)])

    lease = record["lease"]
    document = json.dumps(lease, indent=2, ensure_ascii=False) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(document, encoding="utf-8")
        print(
            f"issued {lease['lease_id']} for {args.task_id} -> {args.environment} "
            f"(expires {lease['expires_at']}); written to {args.output}"
        )
    else:
        print(document, end="")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    try:
        state_store = LeaseStateStore(args.state_dir, require_existing=True)
        record = state_store.get(args.lease_id)
        if record is None:
            return _print_blocked([f"lease {args.lease_id} is not in the durable state store"])
        if not isinstance(record.get("lease"), dict):
            return _print_blocked(
                [f"lease state record for {args.lease_id} carries no lease; refusing to act on it"]
            )
        state_store.revoke(record["lease"], reason=args.reason)
    except LeaseError as exc:
        return _print_blocked([str(exc)])
    print(f"revoked {args.lease_id}: {args.reason}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    try:
        state_store = LeaseStateStore(args.state_dir, require_existing=True)
        record = state_store.get(args.lease_id)
    except LeaseError as exc:
        return _print_blocked([str(exc)])
    if record is None:
        return _print_blocked([f"lease {args.lease_id} is not in the durable state store"])
    # The stored lease carries the signature and nonce; a status query has no
    # business handing those back out.
    stored = record.get("lease")
    summary = {key: value for key, value in record.items() if key != "lease"}
    if isinstance(stored, dict):
        summary["target_environment"] = stored.get("target_environment")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if record.get("state") == STATE_ISSUED else 1


def _print_blocked(errors: list[str]) -> int:
    print("release lease issuance blocked:", file=sys.stderr)
    for error in errors:
        print(f"- {error}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    issue = sub.add_parser("issue", help="Issue a signed lease when preconditions hold.")
    issue.add_argument("--task-id", required=True)
    issue.add_argument("--environment", required=True, choices=list(TARGET_ENVIRONMENTS))
    issue.add_argument("--action", default=DEFAULT_ACTION)
    issue.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    issue.add_argument("--status", type=Path, default=DEFAULT_STATUS)
    issue.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    issue.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    issue.add_argument("--archive-dir", type=Path, default=DEFAULT_ARCHIVE_DIR)
    issue.add_argument(
        "--release-sha",
        default=None,
        help="Deployed SHA when it differs from the candidate SHA (evidence-only descendant).",
    )
    issue.add_argument("--output", type=Path, default=None)
    _add_common_arguments(issue)
    issue.set_defaults(handler=_cmd_issue)

    revoke = sub.add_parser("revoke", help="Revoke an issued lease so it can never be consumed.")
    revoke.add_argument("lease_id")
    revoke.add_argument("--reason", required=True)
    _add_common_arguments(revoke)
    revoke.set_defaults(handler=_cmd_revoke)

    show = sub.add_parser("show", help="Print lease lifecycle state without the credential.")
    show.add_argument("lease_id")
    _add_common_arguments(show)
    show.set_defaults(handler=_cmd_show)

    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
