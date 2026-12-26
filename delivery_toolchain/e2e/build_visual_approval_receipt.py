#!/usr/bin/env python3
"""Build the tier1 remote visual approval receipt from the raw Staging audit.

The receipt consumed by ``check_product_grade_ci_gates.validate_remote_visual_approval``
used to be hand-assembled, which let it declare ``console_errors=0`` and
observed web/api release SHAs that the raw audit never recorded. This builder
derives every receipt field from recorded inputs instead:

* per-slot console errors, HTTP errors and overflow come from the raw audit's
  ``slots``, judged by the validator's own ``read_slot_observation``; each kind
  alone rejects the receipt;
* ``web_release_sha`` / ``api_release_sha`` come only from the audit's
  ``release_identity`` response; any non-200 response or missing value stays
  ``null`` and is marked ``unobserved``;
* screenshot hashes are recomputed from the files and must match the audit;
* every input file is recorded with its path and sha256.

The builder never emits ``passed``, ``approved``, tier2 or human sign-off
fields. Its only statuses are ``automated_approved`` (tier1 automated checks
all clean) and ``automated_rejected`` (receipt written, exit 1). Malformed or
incomplete input writes nothing and exits 2.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.check_product_grade_ci_gates import (  # noqa: E402
    HTML_PATH,
    KNOWN_ROLES,
    NON_BUSINESS_ROLES,
    REQUIRED_VISUAL_ROUTES,
    REQUIRED_VISUAL_VIEWPORTS,
    SLOT_CHECK_LABELS,
    get_sha256,
    read_slot_observation,
)

ACCEPTANCE_TIER = "tier1"
STATUS_CLEAN = "automated_approved"
STATUS_REJECTED = "automated_rejected"
EXIT_CLEAN = 0
EXIT_REJECTED = 1
EXIT_INVALID_INPUT = 2
INTAKE_ROUTE = "/intake/:intakeId"
INTAKE_DETAIL_PATH = re.compile(r"/intake/[^/?#]+(\?[^#]*)?")
SHA40 = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class AuditInputError(ValueError):
    """The raw audit is malformed or incomplete; no receipt may be produced."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require(mapping: Mapping[str, Any], key: str, kind: type | tuple[type, ...], label: str) -> Any:
    if key not in mapping:
        raise AuditInputError(f"{label}.{key} is missing")
    value = mapping[key]
    # bool is an int subclass; never accept it where an int count is required.
    if kind is int and type(value) is not int:
        raise AuditInputError(f"{label}.{key} must be an integer")
    if not isinstance(value, kind):
        names = kind.__name__ if isinstance(kind, type) else "/".join(k.__name__ for k in kind)
        raise AuditInputError(f"{label}.{key} must be {names}")
    return value


def _canonical_route(route_path: str) -> str:
    # The capture tool records canonical cases as /intake/<id>?intakeKind=canonical.
    return INTAKE_ROUTE if INTAKE_DETAIL_PATH.fullmatch(route_path) else route_path


def _observed_sha(value: Any) -> str | None:
    return value if isinstance(value, str) and SHA40.fullmatch(value) else None


def _release_identity(audit: Mapping[str, Any]) -> dict[str, Any]:
    record = _require(audit, "release_identity", dict, "audit")
    http_status = _require(record, "status", int, "audit.release_identity")
    body = record.get("body")
    observation: dict[str, Any] = {"http_status": http_status}
    api_sha = web_sha = None
    if http_status == 200 and isinstance(body, dict):
        api_sha = _observed_sha(body.get("release_sha"))
        web_sha = _observed_sha(body.get("web_release_sha"))
    elif isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = body["error"].get("code")
        if isinstance(code, str):
            observation["error_code"] = code
    observation["api_release_sha"] = "observed" if api_sha else "unobserved"
    observation["web_release_sha"] = "observed" if web_sha else "unobserved"

    # VDC-005 is the audit's own reading of the same response. It may not
    # contradict the raw release-identity output in either direction.
    vdc = audit.get("vdc")
    version_check = vdc.get("vdc_005_version_check") if isinstance(vdc, dict) else None
    if not isinstance(version_check, dict):
        raise AuditInputError("audit.vdc.vdc_005_version_check is missing")
    for field, derived in (("api_release_sha", api_sha), ("web_release_sha", web_sha)):
        if field not in version_check:
            raise AuditInputError(f"audit.vdc.vdc_005_version_check.{field} is missing")
        if version_check[field] != derived:
            raise AuditInputError(
                f"audit.vdc.vdc_005_version_check.{field} contradicts the release_identity response"
            )
    return {"api_release_sha": api_sha, "web_release_sha": web_sha, "observation": observation}


def _business_actor(audit: Mapping[str, Any]) -> dict[str, Any]:
    account = _require(audit, "business_account", dict, "audit")
    username = _require(account, "username", str, "audit.business_account")
    roles = _require(account, "roles", list, "audit.business_account")
    if not username.strip():
        raise AuditInputError("audit.business_account.username is empty")
    if not roles or not all(isinstance(role, str) for role in roles):
        raise AuditInputError("audit.business_account.roles must be a non-empty list of strings")
    unknown = sorted(set(roles) - KNOWN_ROLES)
    if unknown:
        raise AuditInputError(f"audit.business_account.roles has unknown roles {unknown}")
    login_ok = _require(account, "ok", bool, "audit.business_account")
    bootstrap = _require(audit, "bootstrap_check", dict, "audit")
    bootstrap_status = _require(bootstrap, "status", int, "audit.bootstrap_check")
    return {
        "actor": username,
        "actor_roles": list(roles),
        "authenticated": login_ok and bootstrap_status == 200,
        "authenticated_business_role": (
            login_ok and bootstrap_status == 200 and not (set(roles) & NON_BUSINESS_ROLES)
        ),
    }


def _na_routes(audit: Mapping[str, Any], observed_routes: set[str]) -> list[dict[str, str]]:
    """Derive the intake N/A exemption from the audit's own discovery record."""
    if INTAKE_ROUTE in observed_routes:
        return []
    discovery = _require(audit, "discovered_intake_case", dict, "audit")
    if _require(discovery, "links", list, "audit.discovered_intake_case"):
        # A readable intake case existed, so its slots had to be captured.
        return []
    if discovery.get("cases") or discovery.get("selected_case_id"):
        raise AuditInputError("audit.discovered_intake_case.links contradicts the recorded cases")
    return [{
        "route": INTAKE_ROUTE,
        "reason": "raw audit discovered_intake_case.links is empty: 0 readable intake cases",
    }]


def _slot_observations(
    audit: Mapping[str, Any], screenshot_dir: Path, output_dir: Path
) -> list[dict[str, Any]]:
    slots = _require(audit, "slots", list, "audit")
    observations = []
    seen: set[tuple[str, int]] = set()
    for index, slot in enumerate(slots):
        label = f"audit.slots[{index}]"
        if not isinstance(slot, dict):
            raise AuditInputError(f"{label} must be an object")
        route = _canonical_route(_require(slot, "route_path", str, label))
        viewport = _require(slot, "width_px", int, label)
        if route not in REQUIRED_VISUAL_ROUTES or viewport not in REQUIRED_VISUAL_VIEWPORTS:
            raise AuditInputError(f"{label} has an unexpected route/viewport {route!r}/{viewport}")
        if (route, viewport) in seen:
            raise AuditInputError(f"{label} duplicates route/viewport {route!r}/{viewport}")
        seen.add((route, viewport))

        counts, problems = read_slot_observation(slot, label)
        if problems:
            raise AuditInputError("; ".join(problems))
        scroll_width = _require(slot, "scroll_width", int, label)
        inner_width = _require(slot, "inner_width", int, label)
        # overflow_px is relative to inner_width, so a wider inner_width hides overflow.
        if inner_width != viewport or slot["overflow_px"] != max(0, scroll_width - inner_width):
            raise AuditInputError(f"{label}.overflow_px contradicts the measured widths")

        file_name = _require(slot, "file_name", str, label)
        audit_sha = _require(slot, "sha256", str, label)
        if not SHA256.fullmatch(audit_sha):
            raise AuditInputError(f"{label}.sha256 must be a lowercase sha256 hex digest")
        if not file_name or Path(file_name).is_absolute() or ".." in Path(file_name).parts:
            raise AuditInputError(f"{label}.file_name must be a relative path inside the screenshot dir")
        image_path = (screenshot_dir / file_name).resolve()
        if not image_path.is_file():
            raise AuditInputError(f"{label} screenshot {file_name!r} is missing")
        actual_sha = get_sha256(image_path)
        if actual_sha != audit_sha:
            raise AuditInputError(f"{label} screenshot {file_name!r} sha256 differs from the audit")
        if not image_path.is_relative_to(output_dir):
            raise AuditInputError(f"{label} screenshot must sit inside the receipt directory")

        observations.append({
            "route": route,
            "viewport": viewport,
            "path": image_path.relative_to(output_dir).as_posix(),
            "sha256": actual_sha,
            "counts": counts,
            "console_errors": list(slot["console_errors"]),
            "http_errors": [dict(entry) for entry in slot["http_errors"]],
            "has_horizontal_overflow": slot["has_horizontal_overflow"],
            "overflow_px": slot["overflow_px"],
        })
    return observations


def build_receipt(
    audit_path: Path, *, screenshot_dir: Path | None = None, output_path: Path
) -> dict[str, Any]:
    """Return the receipt derived from ``audit_path``; raise ``AuditInputError`` on bad input."""
    audit_path = Path(audit_path).resolve()
    screenshot_dir = Path(screenshot_dir).resolve() if screenshot_dir else audit_path.parent
    output_dir = Path(output_path).resolve().parent
    try:
        raw = audit_path.read_bytes()
    except OSError as exc:
        raise AuditInputError(f"audit file is unreadable: {exc}") from exc
    try:
        audit = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuditInputError(f"audit file is not valid JSON: {exc}") from exc
    if not isinstance(audit, dict):
        raise AuditInputError("audit file must be a JSON object")

    candidate_sha = _require(audit, "expected_release_sha", str, "audit")
    if not SHA40.fullmatch(candidate_sha):
        raise AuditInputError("audit.expected_release_sha must be a full 40-character SHA")
    fixture_count = _require(audit, "production_fixture_count", int, "audit")
    if fixture_count != len(_require(audit, "fixture_marker_hits", list, "audit")):
        raise AuditInputError("audit.production_fixture_count contradicts fixture_marker_hits")
    actor = _business_actor(audit)
    identity = _release_identity(audit)
    observations = _slot_observations(audit, screenshot_dir, output_dir)

    observed_routes = {entry["route"] for entry in observations}
    na_routes = _na_routes(audit, observed_routes)
    required = {
        (route, viewport)
        for route in REQUIRED_VISUAL_ROUTES - {entry["route"] for entry in na_routes}
        for viewport in REQUIRED_VISUAL_VIEWPORTS
    }
    missing = sorted(required - {(entry["route"], entry["viewport"]) for entry in observations})
    if missing:
        raise AuditInputError(f"audit is missing required route/viewport slots {missing}")

    totals = {check: sum(entry["counts"][check] for entry in observations) for check in SLOT_CHECK_LABELS}
    served = identity["api_release_sha"] if identity["api_release_sha"] == identity["web_release_sha"] else None

    defects = []
    if not actor["authenticated"]:
        defects.append("business account login or operator bootstrap did not succeed")
    elif not actor["authenticated_business_role"]:
        defects.append("audit actor holds a non-business (platform admin) role")
    for entry in observations:
        for check, count in entry["counts"].items():
            if count:
                defects.append(
                    f"{entry['route']} @{entry['viewport']} recorded {count} {SLOT_CHECK_LABELS[check]}"
                )
    if fixture_count != 0:
        defects.append(f"audit recorded {fixture_count} production fixture marker(s)")
    for field in ("api_release_sha", "web_release_sha"):
        if identity[field] is None:
            defects.append(f"{field} is unobserved in the release-identity response")
        elif identity[field] != candidate_sha:
            defects.append(f"{field} differs from the audited release candidate")

    html_sha = get_sha256(HTML_PATH)
    if html_sha is None:
        raise AuditInputError(f"canonical Package 10 HTML is missing at {HTML_PATH}")

    return {
        "status": STATUS_REJECTED if defects else STATUS_CLEAN,
        "acceptance_tier": ACCEPTANCE_TIER,
        "defects": defects,
        "generator": "delivery_toolchain/e2e/build_visual_approval_receipt.py",
        "inputs": {
            "audit": {"path": str(audit_path), "sha256": _sha256_bytes(raw)},
            "screenshot_dir": str(screenshot_dir),
            "canonical_html": {"path": str(HTML_PATH), "sha256": html_sha},
        },
        "audit_recorded_at_utc": audit.get("recorded_at_utc"),
        "audit_environment": audit.get("environment"),
        "audit_base_url": audit.get("base_url"),
        "authenticated": actor["authenticated"],
        "actor": actor["actor"],
        "actor_roles": actor["actor_roles"],
        "canonical_html_sha256": html_sha,
        "release_sha": candidate_sha,
        "web_release_sha": identity["web_release_sha"],
        "api_release_sha": identity["api_release_sha"],
        "release_identity_observation": identity["observation"],
        "production_fixture_count": fixture_count,
        "viewports": sorted({entry["viewport"] for entry in observations}),
        "routes": sorted(observed_routes),
        "na_routes": na_routes,
        "automated_checks": {
            "authenticated_business_role": actor["authenticated_business_role"],
            **totals,
        },
        "screenshots": [
            {
                "route": entry["route"],
                "viewport": entry["viewport"],
                # Only a served, matching identity binds a screenshot to a release.
                "release_sha": served,
                "path": entry["path"],
                "sha256": entry["sha256"],
                "console_error_count": entry["counts"]["console_errors"],
                "console_errors": entry["console_errors"],
                "http_error_count": entry["counts"]["http_errors"],
                "http_errors": entry["http_errors"],
                "has_horizontal_overflow": entry["has_horizontal_overflow"],
                "overflow_px": entry["overflow_px"],
            }
            for entry in observations
        ],
    }


def _write_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--audit", required=True, type=Path, help="raw staging-business-visual-audit.json")
    parser.add_argument(
        "--screenshot-dir", type=Path, help="directory holding the audited PNGs (default: the audit's directory)"
    )
    parser.add_argument("--output", required=True, type=Path, help="receipt path to write")
    args = parser.parse_args(argv)
    try:
        receipt = build_receipt(args.audit, screenshot_dir=args.screenshot_dir, output_path=args.output)
    except AuditInputError as exc:
        print(f"build_visual_approval_receipt: refused, no receipt written: {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    _write_atomic(args.output, receipt)
    print(f"build_visual_approval_receipt: {receipt['status']} -> {args.output}")
    for defect in receipt["defects"]:
        print(f"  defect: {defect}")
    return EXIT_REJECTED if receipt["defects"] else EXIT_CLEAN


if __name__ == "__main__":
    raise SystemExit(main())
