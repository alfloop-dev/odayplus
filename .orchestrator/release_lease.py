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
long the lease lives. The repository, ref, commit and store a caller names are
only compared: the values used are those of the Supervisor's own configuration
and of the configured remote (``release_lease_integration``).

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
import inspect
import json
import os
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
ROOT = THIS_DIR.parent
SCRIPTS_DIR = ROOT / "scripts"
for _entry in (str(ROOT), str(THIS_DIR), str(SCRIPTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from task_archive import (  # noqa: E402
    TERMINAL_OUTCOME_SUPERSEDED,
    archive_correction_path,
    archive_task_path,
    normalize_task_id,
    task_satisfies_dependency,
    terminal_outcome_for,
    validate_archive_correction_record,
)

from delivery_toolchain.release.check_runtime_admission import (  # noqa: E402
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
    dispatch_binding_errors,
    load_private_key,
    load_public_key,
    public_key_id,
)

DONE_STATUS = "done"
ISSUER_NAME = ".orchestrator/release_lease.py"
# The one public class, and dependency state, for archive evidence that exists but
# cannot be read or contradicts itself.
ARCHIVE_UNREADABLE = "release archive evidence cannot be read"


def _validated_schema_fields(config: Any) -> tuple[str, str] | None:
    if not isinstance(config, dict):
        return None
    schema = config.get("schema")
    if schema is None:
        return "tasks", "id"
    if not isinstance(schema, dict):
        return None
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    if (
        not isinstance(tasks_path, str)
        or not tasks_path.strip()
        or not isinstance(task_id_field, str)
        or not task_id_field.strip()
    ):
        return None
    return tasks_path, task_id_field


def _schema_fields(config: Any) -> tuple[str, str]:
    validated = _validated_schema_fields(config)
    return validated if validated is not None else ("tasks", "id")


def _task_index(
    status: dict[str, Any],
    task_id: str,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(status, dict):
        return None
    tasks_path, task_id_field = _schema_fields(config)
    tasks = status.get(tasks_path)
    if not isinstance(tasks, list):
        return None
    for task in tasks:
        if isinstance(task, dict) and normalize_task_id(task.get(task_id_field)) == task_id:
            return task
    return None


def dependency_errors(
    status: Any,
    task_id: str,
    *,
    archive_dir: Path | None = None,
    archived_states: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> list[str]:
    """Return why *task_id*'s dependency graph does not authorise a release yet.

    Every id in `depends_on` must resolve to a task that is `done`. A dependency
    that cannot be resolved at all is a blocker, not a pass: an unknown
    dependency is exactly the case where the Supervisor does not know whether
    the prerequisite work happened.
    """

    if not isinstance(status, dict):
        return ["status document must be a JSON object"]
    tasks_path, _ = _schema_fields(config)
    if not isinstance(status.get(tasks_path), list):
        return ["status document has no tasks list"]

    # Use the same case-sensitive identity/list as request and dispatch lookup.
    task = _task_index(status, normalize_task_id(task_id), config=config)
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
        state = _dependency_state(status, dependency_id, archive_dir, archived_states=archived_states, config=config)
        if state is None:
            errors.append(
                f"dependency {dependency_id} of {task_id} cannot be resolved in the status "
                "document or the task archive; refusing to assume it is complete"
            )
        elif state == DONE_STATUS:
            continue
        elif state == ARCHIVE_UNREADABLE:
            errors.append(f"dependency {dependency_id} of {task_id}: {ARCHIVE_UNREADABLE}")
        else:
            errors.append(
                f"dependency {dependency_id} of {task_id} is {state!r}, expected {DONE_STATUS!r}"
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
    status: dict[str, Any],
    dependency_id: str,
    archive_dir: Path | None,
    *,
    archived_states: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> str | None:
    normalized = normalize_task_id(dependency_id)
    task = _task_index(status, normalized, config=config)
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


def archive_contradicts_itself(archived: dict[str, Any], task_id: str | None = None) -> bool:
    """Return True when an archive names another task, or two terminal states.

    Older writers left some fields out, so only a field that is present counts.
    """
    snapshot = archived.get("task")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    ids = {normalize_task_id(doc[key]) for doc, key in ((archived, "task_id"), (snapshot, "id")) if key in doc}
    states = {
        str(doc[key]).strip().lower()
        for doc, key in ((archived, "terminal_status"), (snapshot, "status")) if key in doc
    }
    return len(ids | ({task_id} if task_id is not None else set())) > 1 or len(states) > 1


def _is_typed_correction(record: Any) -> bool:
    """Return True for the field types the canonical correction writer uses.

    The shared validator compares and converts loosely, so it would take True for
    version 1 and an object for a timestamp.
    """
    return isinstance(record, dict) and type(record.get("schema_version")) is int and all(
        isinstance(record.get(field), str)
        for field in (
            "type", "task_id", "actor", "coordination_task_id", "reason",
            "evidence_ref", "invalidated_at", "snapshot_sha256",
        )
    )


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
    if archive_contradicts_itself(archived, normalized):
        return ARCHIVE_UNREADABLE
    if correction is not None:
        if not _is_typed_correction(corr_payload) or validate_archive_correction_record(
            corr_payload, normalized, snap_bytes
        ):
            return ARCHIVE_UNREADABLE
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
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, str | None]:
    """Pre-read every archived dependency state once for a fixed-order pass."""
    states: dict[str, str | None] = {}
    if archive_dir is None or not isinstance(status, dict):
        return states
    task = _task_index(status, normalize_task_id(task_id), config=config)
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
        if _task_index(status, normalized, config=config) is None and normalized not in states:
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
    archived_states: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> list[str]:
    """Return every precondition that blocks issuing a lease for this request."""

    errors: list[str] = []
    if not isinstance(target_environment, str) or target_environment not in TARGET_ENVIRONMENTS:
        errors.append(
            f"target_environment {target_environment!r} must be one of {list(TARGET_ENVIRONMENTS)}"
        )
    errors.extend(dependency_errors(
        status,
        task_id,
        archive_dir=archive_dir,
        archived_states=archived_states,
        config=config,
    ))
    errors.extend(manifest_errors)

    candidate_sha = None
    release = registry.get("release") if isinstance(registry, dict) else None
    if isinstance(release, dict):
        candidate = release.get("candidate_sha")
        if isinstance(candidate, str) and SHA_PATTERN.fullmatch(candidate):
            candidate_sha = candidate

    expected_digest = manifest.get("manifest_digest") if manifest and not manifest_errors else None
    errors.extend(
        registry_admission_errors(
            registry,
            release_sha=release_sha or candidate_sha or "",
            environment=target_environment,
            expected_manifest_digest=expected_digest,
            allowed_environments=TARGET_ENVIRONMENTS,
            root=root,
        )
    )
    return errors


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
    archive_dir: Path | None = None,
    issued_at: datetime | None = None,
    root: Path = ROOT,
    request_fingerprint: str | None = None,
    approval_id: str | None = None,
    approval_nonce_digest: str | None = None,
    github_repository: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
    lineage_recovery: dict[str, Any] | None = None,
    before_write: Callable[[dict[str, Any]], bool] | None = None,
    write_guard: Callable[[dict[str, Any]], AbstractContextManager[bool]] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mint a lease and return its complete first durable issuance snapshot.

    The registry judges the commit that is signed, ``dispatch_ref_sha``: it is the
    commit the workflow runs from, and the candidate it may only add evidence to
    comes from the registry and manifest. Callers resolve the source from trusted
    settings first (``release_lease_integration``); this never takes a second SHA.

    The caller must preserve this exact record through readback and cleanup CAS;
    a later read cannot redefine which record this signing operation wrote.
    The CLI exposes only its nested lease, never the state-store envelope.
    """

    binding_errors = dispatch_binding_errors(
        github_repository=github_repository,
        dispatch_ref=dispatch_ref,
        dispatch_ref_sha=dispatch_ref_sha,
        required=True,
    )
    if binding_errors:
        # Without an exact commit there is nothing for the registry to judge.
        raise LeaseIssuanceError(binding_errors)
    errors = issuance_errors(
        status=status,
        registry=registry,
        manifest=manifest,
        manifest_errors=manifest_errors,
        task_id=task_id,
        target_environment=target_environment,
        release_sha=dispatch_ref_sha,
        archive_dir=archive_dir,
        root=root,
        config=config,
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
        github_repository=github_repository,
        dispatch_ref=dispatch_ref,
        dispatch_ref_sha=dispatch_ref_sha,
        lineage_recovery=lineage_recovery,
    )
    record_kwargs: dict[str, Any] = {
        "issued_by": ISSUER_NAME,
        "before_write": before_write,
    }
    if write_guard is not None:
        sig = inspect.signature(state_store.record_issued)
        if "write_guard" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            record_kwargs["write_guard"] = write_guard
    return state_store.record_issued(lease, **record_kwargs)


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        type=str,
        required=True,
        help=(
            "The gs://bucket/prefix store the lease belongs to. There is no default: issue "
            "refuses any store but the trusted one of the environment, and revoke and show "
            "must name the store the lease was issued in."
        ),
    )
    parser.add_argument(
        "--private-key-file",
        type=Path,
        default=None,
        help=(
            "Optional Ed25519 offline key (or ODP_RELEASE_LEASE_PRIVATE_KEY); issue still "
            "requires and verifies the configured Secret Manager signer identity."
        ),
    )


def _cmd_issue(args: argparse.Namespace) -> int:
    # Imported here because the Supervisor bridge imports this module.
    from common import ConfigError
    from release_lease_integration import (
        issue_manual_release_lease,
        load_private_key_from_secret_reference,
        load_trusted_issuer_config,
    )
    from supervisor import commit_canonical_task_transition

    try:
        config = load_trusted_issuer_config(ROOT)
    except ConfigError as exc:
        return _print_blocked([str(exc)])

    has_override = args.private_key_file is not None or bool(os.environ.get("ODP_RELEASE_LEASE_PRIVATE_KEY"))

    @cache
    def _private_key_loader(secret_reference: str):
        # An offline key is a convenience input, not an alternative authority.
        # Pin it to the very same configured signer the Supervisor uses. Keep
        # the key only in this invocation, never in a file/child environment.
        configured_key = load_private_key_from_secret_reference(secret_reference)
        if has_override:
            override = load_private_key(key_path=args.private_key_file)
            if public_key_id(override.public_key()) != public_key_id(configured_key.public_key()):
                raise LeaseIssuanceError("offline signing key_id does not match the configured signer")
        return configured_key

    def _public_key_loader(secret_reference: str):
        # The operator's mutually matching private/public pair cannot establish
        # its own identity. The bridge calls this existing verification hook
        # before opening a store or claiming the canonical approval.
        public_key = load_public_key()
        configured_key = _private_key_loader(secret_reference)
        if public_key_id(public_key) != public_key_id(configured_key.public_key()):
            raise LeaseIssuanceError("verification key_id does not match the configured signer")
        return public_key

    lease, errors = issue_manual_release_lease(
        config,
        task_id=args.task_id,
        target_environment=args.environment,
        github_repository=args.github_repository,
        dispatch_ref=args.dispatch_ref,
        dispatch_ref_sha=args.dispatch_ref_sha,
        state_uri=args.state_dir,
        allowed_action=args.action,
        ttl_seconds=args.ttl_seconds,
        commit_status=commit_canonical_task_transition,
        private_key_loader=_private_key_loader,
        public_key_loader=_public_key_loader if has_override else None,
        state_store_factory=LeaseStateStore,
    )
    if lease is None or errors:
        return _print_blocked(errors or ["release lease issuance blocked"])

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
    issue.add_argument(
        "--ttl-seconds",
        type=int,
        default=None,
        help="Optional TTL override (must not exceed the trusted config ttl_seconds).",
    )
    issue.add_argument(
        "--github-repository",
        default=None,
        help="Expected owner/repository; must name the repository the Supervisor is configured for.",
    )
    issue.add_argument(
        "--dispatch-ref",
        default=None,
        help="Expected git branch or tag; must be the ref configured for the environment.",
    )
    issue.add_argument(
        "--dispatch-ref-sha",
        default=None,
        help="Approved commit; must be what the configured remote holds at that ref now.",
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
