#!/usr/bin/env python3
"""Assisted Listing Intake v1 release drill / gate harness (ODP-INTAKE-RELEASE-001).

Executes the governed release phases in the required order and emits JSON
evidence per phase plus a summary report:

    readiness   §12 fail-closed gates, flag governance, surrogate rejection
    migration   staging backfill → reconciliation → scoped rollback proof
    shadow      shadow processing canary metrics (runbook §4 Phase 4)
    killswitch  rollback trigger + §5.2 mechanism order drill
    restore     reliability contract §4 restore order (runs after rollback)
    canary      tenant/source write canary ladder (units 3+ BLOCKED until
                their exact entry gates — §12 approvals + live evidence —
                pass; passed only via recorded live results)
    uat         role-based operator UAT (sealed Playwright artifact)
    cutover     governed cutover gate — BLOCKED while any §12 row is
                pending, live runtime evidence is unrecorded, or production
                canary units 3-7 lack current passing evidence; AUTHORIZED
                only during a fresh --phase all run after every approval and
                the complete live ladder pass

The harness fails closed: any pending approval, enabled production flag,
governance-config drift, missing live runtime evidence, or an incomplete
production canary ladder blocks the cutover phase and exits nonzero on
drift. Live evidence is supplied only through the governed, schema-validated register
infra/assisted-listing-intake/live_runtime_evidence.yaml (human-recorded
via task PR — there is no CLI override).

Usage:
    python3 delivery_toolchain/release/assisted_listing_intake/run.py --phase all \
        --output-dir docs/evidence/completion/ODP-INTAKE-RELEASE-001
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import decode_strict_json_bytes  # noqa: E402
from modules.listing.application.intake_release_governance import (  # noqa: E402
    check_live_runtime_evidence,
    check_release_authority,
    load_release_config,
)

PHASE_ORDER = (
    "readiness",
    "migration",
    "shadow",
    "killswitch",
    "restore",
    "canary",
    "uat",
    "cutover",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write(output_dir: Path, name: str, payload: dict[str, Any]) -> None:
    """Replace one report atomically using a per-call temp file."""
    output_dir.mkdir(parents=True, exist_ok=True)
    encoded = (
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=output_dir, prefix=f".{name}.json.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(tmp_name, output_dir / f"{name}.json")
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _refused(phase: str, reason: str) -> dict[str, Any]:
    """What a phase leaves behind until it has a verdict of its own."""
    result = {"phase": phase, "passed": False, "invalid_receipt": True, "error": reason}
    if phase in ("cutover", "release-drill-report"):
        result.update(cutover_blocked=True, cutover_authorized=False, blocked_reasons=[reason])
    return result


def _refuse_all(output_dir: Path, names: tuple[str, ...], reason: str) -> list[str]:
    """Replace every earlier verdict, the ones that can authorize first.

    Each file is tried even if another one failed. What is returned still holds
    whatever an earlier run left there and is not a verdict of this run.
    """
    stale: list[str] = []
    for name in reversed(names):
        try:
            _write(output_dir, name, _refused(name, reason))
        except OSError as exc:
            stale.append(f"{name}.json ({type(exc).__name__})")
    return stale


def _load_existing(output_dir: Path, name: str) -> dict[str, Any] | None:
    try:
        data = decode_strict_json_bytes((output_dir / f"{name}.json").read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        return _refused(name, f"malformed existing {name}.json: {exc}")
    if not isinstance(data, dict):
        return _refused(name, f"malformed existing {name}.json: expected JSON object")
    return data


def run_readiness(config, output_dir: Path) -> dict[str, Any]:
    from delivery_toolchain.release.assisted_listing_intake.gates import (
        check_feature_flags,
        check_production_readiness,
    )

    authority = check_release_authority(config)
    flags = check_feature_flags(config)
    production = check_production_readiness()
    result = {
        "phase": "readiness",
        "checked_at": _now(),
        "release_authority": authority,
        "feature_flags": flags,
        "production_readiness": production,
        # Readiness passes when the fail-closed state is intact: flags off
        # and governed, surrogates provably rejected, cutover blocked while
        # any §12 row is pending.
        "passed": flags["passed"] and production["passed"] and authority["cutover_blocked"] == bool(authority["pending_owners"]),
    }
    _write(output_dir, "readiness", result)
    return result


def run_cutover_gate(
    config,
    output_dir: Path,
    phase_results: dict[str, dict[str, Any]],
    *,
    fresh_phase_names: set[str] | None = None,
    governance_history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from delivery_toolchain.release.assisted_listing_intake.drills import (
        _extract_not_executed_targets,
        canary_entry_state,
        check_governance_source,
        check_governed_uat_object,
        final_approval_errors,
        governance_location_errors,
        live_register_errors,
        read_governance_history,
        uat_authorization_errors,
        validate_shadow_drill_result,
        validate_uat_drill_result,
    )
    from delivery_toolchain.release.assisted_listing_intake.gates import (
        check_feature_flags,
    )

    authority = check_release_authority(config)
    flags = check_feature_flags(config)
    live = check_live_runtime_evidence(config)
    fresh_phases = fresh_phase_names or set()

    shadow_result = phase_results.get("shadow")
    shadow_valid, shadow_errors = validate_shadow_drill_result(shadow_result, config)
    uat_result = phase_results.get("uat")
    if "uat" in fresh_phases:
        # run_uat checked this receipt when it built it in this process.
        uat_valid = uat_result["passed"] is True
        uat_errors = list(uat_result["validation_errors"])
    else:
        uat_valid, uat_errors = validate_uat_drill_result(uat_result)
    uat_unauthorized = (
        uat_authorization_errors(uat_result, live) if live["recorded"] and uat_valid else []
    )
    # Recorded claims that contradict each other, the canary plan or the UAT run
    # are drift. They fail the phase; a gate that is only pending does not.
    contradictions = [*live_register_errors(config, live, authority), *uat_unauthorized]
    unverified = governance_location_errors(config)
    if live["recorded"]:
        history = governance_history or read_governance_history(config)
        entries = canary_entry_state(config, live, history)
        contradictions += list(history.get("source_drift") or [])
        contradictions += [error for errors in entries["drift"].values() for error in errors]
        if not unverified:
            unverified = [
                error
                for unit, errors in entries["unverified"].items()
                if unit in live["canary_units"]
                for error in errors
            ]
    governance_source: dict[str, Any] | None = None
    if live["recorded"] and authority["all_approved"] and uat_valid and not unverified:
        # Every approval is claimed, so prove the data used is the approved data.
        governance_source = check_governance_source(
            config, {key: uat_result["evidence"][key] for key in ("commit_sha", "tree_sha")}
        )
        unverified = governance_source["unverified"]
        contradictions += governance_source["drift"]
        # Only a register proven to be the approved one may name what is read next.
        if not contradictions and not unverified:
            governed_object = check_governed_uat_object(live)
            unverified = governed_object["unverified"]
            contradictions += governed_object["drift"]
    contradictions = list(dict.fromkeys(contradictions))

    drill_gates = {
        name: (
            shadow_valid
            if name == "shadow"
            else uat_valid
            if name == "uat"
            else bool(result.get("passed"))
        )
        for name, result in phase_results.items()
        if name not in ("cutover",)
    }
    if "shadow" not in drill_gates:
        drill_gates["shadow"] = shadow_valid
    if "uat" not in drill_gates:
        drill_gates["uat"] = uat_valid
    failed_drills = [name for name, ok in drill_gates.items() if not ok]
    required_fresh_phases = {
        "readiness",
        "migration",
        "shadow",
        "killswitch",
        "restore",
        "canary",
        "uat",
    }
    missing_fresh_phases = sorted(required_fresh_phases - fresh_phases)
    canary = phase_results.get("canary") or {}
    canary_drill_complete = canary.get("production_ladder_complete") is True
    live_register_complete = live["production_canary_complete"] is True
    production_ladder_complete = canary_drill_complete and live_register_complete
    canary_evidence_current = (
        canary.get("live_evidence_digest") == live["evidence_digest"]
    )

    # Runbook §4: cutover unblocks only when every §12 row is approved AND
    # live staging runtime evidence is recorded in the governed register AND
    # the current evidence proves every production canary unit through unit 7.
    # Each blocker below is a real unmet gate — none is unconditional.
    blocked_reasons = []
    if authority["pending_owners"]:
        blocked_reasons.append(f"§12 approvals pending: {authority['pending_owners']}")
    if not live["recorded"]:
        blocked_reasons.append(
            "no live staging runtime evidence recorded in "
            "infra/assisted-listing-intake/live_runtime_evidence.yaml "
            f"(missing targets: {live['missing_targets']})"
        )
    if live["recorded"] and not live_register_complete:
        blocked_reasons.append(
            "production canary register incomplete: current governed evidence does "
            "not prove an intact error budget and recorded passing results for "
            f"units 3-7 (missing={live['missing_canary_units']}, "
            f"failed={live['failed_canary_units']})"
        )
    if live["recorded"] and live_register_complete and not canary_drill_complete:
        blocked_reasons.append(
            "production canary drill incomplete: rerun --phase canary through unit 7"
        )
    if live["recorded"] and live_register_complete and not canary_evidence_current:
        blocked_reasons.append(
            "production canary evidence is stale: rerun --phase canary against "
            "the current live_runtime_evidence.yaml register"
        )
    if live["recorded"]:
        blocked_reasons.extend(final_approval_errors(live, authority))
    blocked_reasons.extend([*contradictions, *unverified])
    if missing_fresh_phases:
        blocked_reasons.append(
            "cutover authorization requires fresh in-process drill results; "
            f"rerun --phase all (missing fresh phases: {missing_fresh_phases})"
        )
    # Flags may only be enabled (via dual approval) once every §12 row is
    # approved and live evidence exists; earlier than that is drift. Every
    # reason collected so far is such an unmet prerequisite.
    premature_flags = flags["enabled_production_flags"] if blocked_reasons else []
    if premature_flags:
        blocked_reasons.append(f"production flags enabled prematurely: {premature_flags}")
    if not shadow_valid:
        blocked_reasons.append(f"shadow evidence invalid or incomplete: {shadow_errors}")
    if not uat_valid:
        blocked_reasons.append(f"uat evidence invalid or incomplete: {uat_errors}")
    if failed_drills:
        blocked_reasons.append(f"failed drill phases: {failed_drills}")

    shadow_not_executed = _extract_not_executed_targets(shadow_result)

    cutover_blocked = bool(blocked_reasons)
    cutover_authorized = not cutover_blocked

    # Two valid passing states: (a) BLOCKED fail-closed with flags off and
    # every drill green while gates are pending; (b) AUTHORIZED when every
    # §12 row is approved, live runtime evidence is recorded, and every
    # drill is green. Drift (a premature flag, an "approved" row without
    # evidence, contradictory live claims, a failed drill) fails the phase in
    # either state.
    result = {
        "phase": "cutover",
        "checked_at": _now(),
        "cutover_blocked": cutover_blocked,
        "cutover_authorized": cutover_authorized,
        "blocked_reasons": blocked_reasons,
        "drill_gates": drill_gates,
        "failed_drills": failed_drills,
        "shadow_validation_errors": shadow_errors,
        "uat_validation_errors": uat_errors,
        "uat_authorization_errors": uat_unauthorized,
        "evidence_contradictions": contradictions,
        "governance_source": governance_source,
        "governance_source_errors": unverified,
        "not_executed_targets": shadow_not_executed,
        "fresh_phase_evidence": {
            "required": sorted(required_fresh_phases),
            "present": sorted(fresh_phases),
            "missing": missing_fresh_phases,
        },
        "release_authority": {
            "pending_owners": authority["pending_owners"],
            "all_approved": authority["all_approved"],
            "fail_closed_effects_active": authority["fail_closed_effects_active"],
        },
        "live_runtime_evidence": {
            "register": live["register"],
            "recorded": live["recorded"],
            "recorded_by": live["recorded_by"],
            "evidence_ref": live["evidence_ref"],
            "missing_targets": live["missing_targets"],
        },
        "production_canary": {
            "ladder_complete": production_ladder_complete,
            "drill_complete": canary_drill_complete,
            "register_complete": live_register_complete,
            "evidence_current": canary_evidence_current,
            "evidence_digest": canary.get("live_evidence_digest"),
            "missing_units": live["missing_canary_units"],
            "failed_units": live["failed_canary_units"],
            "error_budget_intact": live["error_budget_intact"],
        },
        "production_flags_disabled": not flags["enabled_production_flags"],
        "rule": config.release_authority.get("cutover_rule"),
        "passed": not premature_flags and not failed_drills and not contradictions,
    }
    _write(output_dir, "cutover", result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phase", choices=(*PHASE_ORDER, "all"), default="all")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "docs/evidence/completion/ODP-INTAKE-RELEASE-001",
        help="Evidence output directory",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Scratch directory for drill databases (default: temp dir)",
    )
    parser.add_argument(
        "--uat-report",
        type=Path,
        default=None,
        help="Sealed Playwright artifact from record_playwright_results.py for the UAT phase",
    )
    parser.add_argument(
        "--infra-dir",
        type=Path,
        default=None,
        help="Override the release governance config directory (tests only)",
    )
    args = parser.parse_args(argv)

    output_dir = args.output_dir
    phases = PHASE_ORDER if args.phase == "all" else (args.phase,)
    verdicts = (*phases, "release-drill-report") if args.phase == "all" else phases
    # Replace every verdict this run is about to give, so that whatever stops it,
    # no earlier green one is left behind.
    if stale := _refuse_all(output_dir, verdicts, "this run stopped before it reached a verdict"):
        reason = f"this run gave no verdict: {output_dir} still holds earlier files {stale}"
        print(f"OUTPUT NOT WRITABLE (fail closed): {reason}", file=sys.stderr)
        print(json.dumps(_refused("release-drill-report", reason), indent=2, sort_keys=True))
        return 2

    try:
        config = load_release_config(args.infra_dir)
    except (OSError, ValueError) as exc:  # drift, or a file that cannot be read or decoded
        print(f"RELEASE CONFIG DRIFT (fail closed): {exc}", file=sys.stderr)
        _refuse_all(output_dir, verdicts, f"release config drift: {exc}")
        return 2

    scratch_ctx = None
    if args.work_dir is None:
        scratch_ctx = tempfile.TemporaryDirectory(prefix="intake-release-drill-")
        work_dir = Path(scratch_ctx.name)
    else:
        work_dir = args.work_dir
        work_dir.mkdir(parents=True, exist_ok=True)

    from delivery_toolchain.release.assisted_listing_intake import drills

    results: dict[str, dict[str, Any]] = {}
    governance_history: dict[str, Any] | None = None
    exit_code = 0
    try:
        for phase in phases:
            if phase == "readiness":
                results["readiness"] = run_readiness(config, output_dir)
            elif phase == "migration":
                results["migration"] = drills.run_migration_reconciliation(work_dir / "migration")
                _write(output_dir, "migration", results["migration"])
            elif phase == "shadow":
                results["shadow"] = drills.run_shadow_drill(config, work_dir / "shadow")
                _write(output_dir, "shadow", results["shadow"])
            elif phase == "killswitch":
                results["killswitch"] = drills.run_killswitch_rollback(config, work_dir / "killswitch")
                _write(output_dir, "killswitch", results["killswitch"])
            elif phase == "restore":
                killswitch = results.get("killswitch") or _load_existing(output_dir, "killswitch")
                migration = results.get("migration") or _load_existing(output_dir, "migration")
                if not killswitch or not migration:
                    print(
                        "restore drill requires killswitch + migration results (run those phases first)",
                        file=sys.stderr,
                    )
                    return 2
                for dep_name, dep_result in (("killswitch", killswitch), ("migration", migration)):
                    if dep_result.get("invalid_receipt"):
                        print(
                            f"restore drill cannot use invalid {dep_name} receipt: "
                            f"{dep_result.get('error', 'malformed receipt')}",
                            file=sys.stderr,
                        )
                        return 2
                results["restore"] = drills.run_restore_drill(
                    work_dir / "restore", killswitch_result=killswitch, migration_result=migration
                )
                _write(output_dir, "restore", results["restore"])
            elif phase == "canary":

                shadow = results.get("shadow") or _load_existing(output_dir, "shadow") or {}
                migration = results.get("migration") or _load_existing(output_dir, "migration") or {}
                killswitch = results.get("killswitch") or _load_existing(output_dir, "killswitch") or {}
                live_now = check_live_runtime_evidence(config)
                governance_history = drills.read_governance_history(config)
                results["canary"] = drills.run_write_canary(
                    config,
                    work_dir / "canary",
                    shadow_result=shadow,
                    migration_result=migration,
                    killswitch_result=killswitch,
                    authority_report=check_release_authority(config),
                    live_evidence_report=live_now,
                    governance_history=governance_history,
                )
                _write(output_dir, "canary", results["canary"])
            elif phase == "uat":
                results["uat"] = drills.run_uat(work_dir / "uat", report_path=args.uat_report)
                _write(output_dir, "uat", results["uat"])
            elif phase == "cutover":
                prior = {
                    name: (results.get(name) or _load_existing(output_dir, name) or {"passed": False})
                    for name in PHASE_ORDER
                    if name != "cutover"
                }
                results["cutover"] = run_cutover_gate(
                    config,
                    output_dir,
                    prior,
                    fresh_phase_names=set(results),
                    governance_history=governance_history,
                )
    finally:
        if scratch_ctx is not None:
            scratch_ctx.cleanup()

    live = check_live_runtime_evidence(config)
    phase_status: dict[str, bool] = {}
    for name, result in results.items():
        if name == "shadow":
            phase_status[name] = drills.validate_shadow_drill_result(result, config)[0]
        else:
            phase_status[name] = bool(result.get("passed"))
    failed = [name for name, ok in phase_status.items() if not ok]
    not_executed: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    if not live["recorded"]:
        seen_targets.add("live_staging_and_production_canary")
        not_executed.append(
            {
                "target": "live_staging_and_production_canary",
                "reason": (
                    "Live staging runtime evidence is not recorded in "
                    "infra/assisted-listing-intake/live_runtime_evidence.yaml "
                    "(Human/Ops gate); production units of the canary ladder stay "
                    "BLOCKED until §12 approvals plus live evidence are recorded."
                ),
                "release_gate": True,
            }
        )
    for result in results.values():
        phase_targets = result.get("not_executed_targets")
        if not isinstance(phase_targets, list):
            continue
        for entry in phase_targets:
            if not isinstance(entry, dict):
                continue
            target = entry.get("target")
            if (
                target == drills.SHADOW_NOT_EXECUTED_TARGET
                and entry.get("release_gate") is not True
            ):
                continue
            if isinstance(target, str) and target and target not in seen_targets:
                seen_targets.add(target)
                not_executed.append(entry)
    if (
        any(phase in results for phase in ("shadow", "canary", "cutover"))
        and drills.SHADOW_NOT_EXECUTED_TARGET not in seen_targets
    ):
        seen_targets.add(drills.SHADOW_NOT_EXECUTED_TARGET)
        not_executed.append(dict(drills.SHADOW_NOT_EXECUTED_ENTRY))
    summary = {
        "task": "ODP-INTAKE-RELEASE-001",
        "design_ref": "ODP-SD-INTAKE-001 v0.2.1",
        "generated_at": _now(),
        "phases_run": list(results),
        "phase_status": phase_status,
        "failed_phases": failed,
        "cutover_blocked": results.get("cutover", {}).get("cutover_blocked"),
        "cutover_authorized": results.get("cutover", {}).get("cutover_authorized"),
        "live_runtime_evidence_recorded": live["recorded"],
        "production_ready": bool(results.get("cutover", {}).get("cutover_authorized")) and not failed,
        "not_executed_targets": not_executed,
        "passed": not failed,
    }
    if "shadow" in results:
        summary["shadow_environment"] = results["shadow"].get("environment")
        summary["shadow_unmeasured_metrics"] = results["shadow"].get("unmeasured_metrics", [])
    if "uat" in results:
        summary["uat_spec"] = results["uat"].get("spec")
        summary["uat_validation_errors"] = results["uat"].get("validation_errors", [])
    if args.phase == "all":
        _write(output_dir, "release-drill-report", summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    if failed:
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
