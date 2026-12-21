#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from PIL import Image

# Paths
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.check_release_gate_registry import (
    REGISTRY_PATH,
    RegistryLoadError,
    load_registry,
    validate_release,
)

ZIP_PATH = ROOT / "docs_archive/00_source_zips/operator_console/r7-20260720-package-10/Oday Plus 營運管理後台 (10).zip"
HTML_PATH = ROOT / "docs_archive/00_source_zips/operator_console/r7-20260720-package-10/extracted/Oday Plus Operator Console.dc.html"
RELEASE_GO_PATH = ROOT / "docs/evidence/PRODUCT_RELEASE_GO_NO_GO.md"
REMOTE_VISUAL_APPROVAL_PATH = (
    ROOT / "docs/evidence/operator_console_r7_remote_visual_approval.json"
)

# Expected SHA256 hashes
EXPECTED_ZIP_SHA = "d1583a00496f928b0765c1756c9671fedf615f12c84c00494d454c983645d7f8"
EXPECTED_HTML_SHA = "cc4e6ae97462bc99b1c2353c792cb3bec40d51a6c5efcfde165e5f47105e661d"
EXPECTED_SCREEN_LABEL_COUNT = 40
REQUIRED_VISUAL_VIEWPORTS = {390, 1024, 1440}
REQUIRED_VISUAL_ROUTES = {
    "/operator",
    "/operator?ws=store",
    "/operator?ws=growth",
    "/operator?ws=network&tab=radar",
    "/operator?ws=network&tab=listings",
    "/operator?ws=govern",
    "/intake/:intakeId",
}
# Per apps/web/features/operator/network/networkUrlState.ts (NETWORK_TAB_ALIASES),
# tab=listings aliases directly to tab=radar, so both routes render the exact
# same UI surface and legitimately produce identical pixels at the same viewport.
ALIASED_VISUAL_ROUTE_GROUPS = (
    frozenset({"/operator?ws=network&tab=radar", "/operator?ws=network&tab=listings"}),
)
DATA_DEPENDENT_VISUAL_ROUTES = {"/intake/:intakeId"}
VALID_ACCEPTANCE_TIERS = {"tier0", "tier1", "tier2"}
NON_PRODUCTION_TIERS = {"tier0", "tier1"}


def _routes_are_same_surface_alias(route_a, route_b):
    return route_a != route_b and any(
        route_a in group and route_b in group for group in ALIASED_VISUAL_ROUTE_GROUPS
    )
CANONICAL_LABEL_IMPLEMENTATIONS = {
    # Package 10's combined reference dialog is intentionally implemented as
    # two focused command dialogs in the canonical runtime.
    "Dialog 轉交／暫停": {"Dialog 轉交收件", "Dialog 暫停 SLA"},
}

def get_sha256(filepath):
    if not filepath.exists():
        return None
    sha256 = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(8192):
            sha256.update(chunk)
    return sha256.hexdigest()

def extract_labels_from_html(html_path):
    if not html_path.exists():
        return set()
    content = html_path.read_text(encoding="utf-8")
    # match data-screen-label="xxx" or data-screen-label='xxx'
    pattern = re.compile(r'data-screen-label=["\']([^"\']+)["\']')
    return set(pattern.findall(content))


RELEASE_AUTHORIZING_FINAL_DECISIONS = {"approved", "approved-with-actions"}
# Closed vocabulary: any qualifier ("go pending ...", "go, subject to ...")
# leaves the decision open and therefore does not authorize release.
RELEASE_AUTHORIZING_STATUS = re.compile(
    r"^(go|approved)(\s+for\s+(release|production))?\.?$"
)


def evaluate_release_go_decision(text):
    """Return (authorized, reason) from the structured fields of the GO/NO-GO record.

    Only an unconditional ``Decision status: go ...`` line plus a Human/Ops
    ``Final decision recorded`` row of approved / approved-with-actions
    authorizes release. A bare "go" substring (which "NO-GO" and the title
    "Go/No-Go" also contain) never does.
    """
    status_match = re.search(r"^Decision status:\s*(.+?)\s*$", text, re.MULTILINE)
    if not status_match:
        return False, "no structured 'Decision status:' line"
    status = " ".join(status_match.group(1).split()).lower()
    if not RELEASE_AUTHORIZING_STATUS.match(status):
        return False, f"decision status is '{status_match.group(1).strip()}', not an unconditional GO"

    final_match = re.search(
        r"^\|\s*Final decision recorded\s*\|[^|\n]*\|\s*([^|\n]+?)\s*\|",
        text,
        re.MULTILINE,
    )
    if not final_match:
        return False, "no 'Final decision recorded' row"
    final = final_match.group(1).strip().lower()
    if final not in RELEASE_AUTHORIZING_FINAL_DECISIONS:
        return False, f"final Human/Ops decision is '{final_match.group(1).strip()}'"
    return True, f"decision status '{status_match.group(1).strip()}', final decision '{final}'"


def validate_remote_visual_approval(path, *, expected_release_sha, tier="tier2"):
    """Check receipt integrity under the caller-declared acceptance tier.

    The caller's ``tier`` is authoritative; a receipt can never downgrade a
    ``tier2`` Production check. Under ``tier0``/``tier1`` (non-production),
    ``status="automated_approved"`` is accepted when accompanied by passing
    ``automated_checks`` (authenticated non-admin business role, zero console
    errors, zero horizontal overflow), and data-dependent detail routes listed
    in ``DATA_DEPENDENT_VISUAL_ROUTES`` may be explicitly recorded in
    ``na_routes`` with a non-empty reason. Under ``tier2`` (default), all 21
    distinct route/viewport screenshots and ``status="approved"`` remain
    mandatory.
    """
    if tier not in VALID_ACCEPTANCE_TIERS:
        return [f"invalid acceptance tier {tier!r}; expected one of {sorted(VALID_ACCEPTANCE_TIERS)}"]
    if not path.exists():
        return ["remote visual approval artifact is missing"]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"remote visual approval artifact is invalid: {exc}"]

    if not isinstance(payload, dict):
        return ["remote visual approval artifact must be an object"]

    errors = []
    is_non_prod = tier in NON_PRODUCTION_TIERS
    if not isinstance(expected_release_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_release_sha):
        errors.append("remote visual expected candidate must be a full 40-character SHA")
    if payload.get("release_sha") != expected_release_sha:
        errors.append("remote visual release_sha must match the canonical release candidate")
    status = payload.get("status")
    allowed_statuses = {"approved", "automated_approved"} if is_non_prod else {"approved"}
    if status not in allowed_statuses:
        if is_non_prod:
            errors.append("remote visual approval status must be approved or automated_approved")
        else:
            errors.append("remote visual approval status must be approved")
    if status == "automated_approved" and is_non_prod:
        auto_checks = payload.get("automated_checks")
        if not isinstance(auto_checks, dict):
            errors.append("automated_approved receipt must include automated_checks")
        else:
            if auto_checks.get("authenticated_business_role") is not True:
                errors.append("automated_checks.authenticated_business_role must be true")
            if type(auto_checks.get("console_errors")) is not int or auto_checks["console_errors"] != 0:
                errors.append("automated_checks.console_errors must be integer 0")
            if (
                type(auto_checks.get("horizontal_overflow_count")) is not int
                or auto_checks["horizontal_overflow_count"] != 0
            ):
                errors.append("automated_checks.horizontal_overflow_count must be integer 0")
    if payload.get("authenticated") is not True:
        errors.append("remote visual run must be authenticated")
    if payload.get("canonical_html_sha256") != EXPECTED_HTML_SHA:
        errors.append("remote visual run targets the wrong Package 10 HTML")
    release_sha = payload.get("release_sha")
    if not isinstance(release_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", release_sha):
        errors.append("remote visual release_sha must be a full 40-character SHA")
    if payload.get("web_release_sha") != release_sha:
        errors.append("remote visual web_release_sha must match release_sha")
    if payload.get("api_release_sha") != release_sha:
        errors.append("remote visual api_release_sha must match release_sha")
    if type(payload.get("production_fixture_count")) is not int or payload["production_fixture_count"] != 0:
        errors.append("remote visual run must prove zero production fixtures")

    exempt_na_routes = set()
    na_routes = payload.get("na_routes")
    if na_routes is not None:
        if not is_non_prod:
            errors.append("na_routes are not permitted for tier2 production visual approval")
        elif not isinstance(na_routes, list):
            errors.append("na_routes must be a list of route/reason objects")
        else:
            for index, entry in enumerate(na_routes):
                label = f"remote visual na_routes[{index}]"
                if not isinstance(entry, dict):
                    errors.append(f"{label} must be an object")
                    continue
                na_route = entry.get("route")
                na_reason = entry.get("reason")
                if not isinstance(na_route, str) or na_route not in DATA_DEPENDENT_VISUAL_ROUTES:
                    errors.append(
                        f"{label} route {na_route!r} is not eligible for N/A exemption"
                    )
                    continue
                if not isinstance(na_reason, str) or not na_reason.strip():
                    errors.append(f"{label} requires a non-empty reason")
                    continue
                exempt_na_routes.add(na_route)

    effective_required_routes = REQUIRED_VISUAL_ROUTES - exempt_na_routes
    viewport_values = payload.get("viewports")
    viewports = {
        value for value in viewport_values if type(value) is int
    } if isinstance(viewport_values, list) else set()
    if not REQUIRED_VISUAL_VIEWPORTS.issubset(viewports):
        errors.append("remote visual run is missing a required viewport")
    route_values = payload.get("routes")
    routes = {
        value for value in route_values if isinstance(value, str)
    } if isinstance(route_values, list) else set()
    if not effective_required_routes.issubset(routes):
        errors.append("remote visual run is missing a required route")

    required_pairs = {
        (route, viewport)
        for route in effective_required_routes
        for viewport in REQUIRED_VISUAL_VIEWPORTS
    }
    screenshots = payload.get("screenshots")
    if not isinstance(screenshots, list):
        return errors + [
            f"remote visual screenshots must contain all {len(required_pairs)} route/viewport pairs"
        ]
    seen_pairs = set()
    seen_paths = set()
    seen_hashes = {}
    seen_pixels = {}
    evidence_root = path.parent.resolve()
    for index, screenshot in enumerate(screenshots):
        label = f"remote visual screenshots[{index}]"
        if not isinstance(screenshot, dict):
            errors.append(f"{label} must be an object")
            continue
        route, viewport = screenshot.get("route"), screenshot.get("viewport")
        if not isinstance(route, str) or type(viewport) is not int or (route, viewport) not in required_pairs:
            errors.append(f"{label} has an invalid route/viewport pair")
            continue
        pair = (route, viewport)
        if pair in seen_pairs:
            errors.append(f"{label} duplicates a route/viewport pair")
        seen_pairs.add(pair)
        if screenshot.get("release_sha") != expected_release_sha:
            errors.append(f"{label} release_sha must match the canonical release candidate")
        ref = screenshot.get("path")
        if not isinstance(ref, str) or not ref.strip() or Path(ref).is_absolute() or ".." in Path(ref).parts:
            errors.append(f"{label} path must stay inside the approval directory")
            continue
        try:
            image_path = (evidence_root / ref).resolve()
            if not image_path.is_relative_to(evidence_root):
                errors.append(f"{label} path must stay inside the approval directory")
                continue
            if image_path in seen_paths:
                errors.append(f"{label} reuses a screenshot path")
            seen_paths.add(image_path)
            actual_hash = get_sha256(image_path)
            if actual_hash is None:
                errors.append(f"{label} original screenshot is missing")
                continue
            if screenshot.get("sha256") != actual_hash:
                errors.append(f"{label} screenshot sha256 mismatch")
            prior_hash_slots = seen_hashes.setdefault(actual_hash, [])
            if any(
                not (prev_viewport == viewport and _routes_are_same_surface_alias(prev_route, route))
                for prev_route, prev_viewport in prior_hash_slots
            ):
                errors.append(f"{label} reuses screenshot content")
            prior_hash_slots.append(pair)
            with image_path.open("rb") as source:
                with Image.open(source) as image:
                    if image.format != "PNG" or image.width != viewport:
                        errors.append(f"{label} must be a PNG with width matching its viewport")
                    image.verify()
                    if image.format == "PNG":
                        # Pillow verifies preceding chunks but stops just after
                        # the IEND header, before its CRC. Check that exact chunk
                        # (zero length + type + CRC + EOF), not merely a suffix.
                        source.seek(-8, os.SEEK_CUR)
                        if source.read(13) != b"\x00\x00\x00\x00IEND\xae\x42\x60\x82":
                            raise ValueError("PNG must end with a complete, valid IEND chunk")
            with Image.open(image_path) as image:
                image.load()
                # Normalize color modes so palette/RGB/RGBA encodings of the
                # same decoded screenshot cannot substitute for another slot.
                pixels = (image.size, hashlib.sha256(image.convert("RGBA").tobytes()).digest())
                prior_pixel_slots = seen_pixels.setdefault(pixels, [])
                if any(
                    not (prev_viewport == viewport and _routes_are_same_surface_alias(prev_route, route))
                    for prev_route, prev_viewport in prior_pixel_slots
                ):
                    errors.append(f"{label} reuses screenshot pixels")
                prior_pixel_slots.append(pair)
        except (OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError) as exc:
            errors.append(f"{label} original screenshot is unreadable or invalid: {exc}")
    if seen_pairs != required_pairs:
        errors.append("remote visual screenshots are missing a required route/viewport pair")
    return errors


def main():
    parser = argparse.ArgumentParser(description="Product-grade CI release gate validator.")
    parser.add_argument("--require-go", action="store_true", help="Enforce go/no-go release authorization presence.")
    parser.add_argument("--report", action="store_true", help="Print verification report.")
    parser.add_argument("--expected-sha", help="Additionally require this SHA to equal the canonical registry candidate (never overrides it).")
    parser.add_argument(
        "--tier",
        choices=("tier0", "tier1", "tier2"),
        default="tier2",
        help="Acceptance tier: tier0/tier1 allow automated visual approval without Production GO/NO-GO; tier2 (default) enforces strict Production gates.",
    )
    args = parser.parse_args()

    success = True
    report_lines = []

    report_lines.append("=== Oday Plus Product-Grade CI Gate Validation ===")
    
    # 1. Verify ZIP SHA
    zip_sha = get_sha256(ZIP_PATH)
    if zip_sha == EXPECTED_ZIP_SHA:
        report_lines.append(f"[PASS] Package 10 ZIP SHA verified: {zip_sha}")
    else:
        report_lines.append(f"[FAIL] Package 10 ZIP SHA mismatch. Got: {zip_sha}, Expected: {EXPECTED_ZIP_SHA}")
        success = False

    # 2. Verify HTML SHA
    html_sha = get_sha256(HTML_PATH)
    if html_sha == EXPECTED_HTML_SHA:
        report_lines.append(f"[PASS] Interactive HTML SHA verified: {html_sha}")
    else:
        report_lines.append(f"[FAIL] Interactive HTML SHA mismatch. Got: {html_sha}, Expected: {EXPECTED_HTML_SHA}")
        success = False

    # 3. Verify screen labels
    html_labels = extract_labels_from_html(HTML_PATH)
    report_lines.append(f"Found {len(html_labels)} unique data-screen-labels in interactive HTML.")
    
    # Dynamic screen-label maps are valid, but every canonical label must exist
    # as an exact source string. Do not pre-seed labels as implementation proof.
    react_source = []
    features_dir = ROOT / "apps/web/features"
    if features_dir.exists():
        for root, _, files in os.walk(features_dir):
            for file in files:
                if file.endswith((".tsx", ".ts", ".js", ".jsx")):
                    try:
                        react_source.append(Path(root, file).read_text(encoding="utf-8"))
                    except Exception:
                        pass
    source_text = "\n".join(react_source)
    react_labels = {label for label in html_labels if label in source_text}
    for canonical_label, implementation_labels in CANONICAL_LABEL_IMPLEMENTATIONS.items():
        if all(label in source_text for label in implementation_labels):
            react_labels.add(canonical_label)

    # Check if there are any labels in HTML that are missing in React
    missing_in_react = html_labels - react_labels
    if missing_in_react:
        report_lines.append("[FAIL] Screen labels defined in HTML but missing in React code:")
        for label in sorted(missing_in_react):
            report_lines.append(f"  - {label}")
        success = False
    else:
        report_lines.append(
            f"[PASS] All {EXPECTED_SCREEN_LABEL_COUNT} Package 10 screen labels exist in React source."
        )

    if len(html_labels) == EXPECTED_SCREEN_LABEL_COUNT:
        report_lines.append(
            f"[PASS] Total Package 10 data-screen-label count is exactly {EXPECTED_SCREEN_LABEL_COUNT}."
        )
    else:
        report_lines.append(
            f"[FAIL] Total data-screen-label count is {len(html_labels)}, "
            f"expected {EXPECTED_SCREEN_LABEL_COUNT}."
        )
        success = False

    # 4. Check go/no-go authorization (tier2 only) and authenticated remote visual evidence.
    if args.require_go:
        if args.tier == "tier2":
            if RELEASE_GO_PATH.exists():
                authorized, reason = evaluate_release_go_decision(
                    RELEASE_GO_PATH.read_text(encoding="utf-8")
                )
                if authorized:
                    report_lines.append(f"[PASS] PRODUCT_RELEASE_GO_NO_GO.md authorizes release ({reason}).")
                else:
                    report_lines.append(
                        f"[FAIL] PRODUCT_RELEASE_GO_NO_GO.md does not authorize release: {reason}."
                    )
                    success = False
            else:
                report_lines.append("[FAIL] --require-go specified but PRODUCT_RELEASE_GO_NO_GO.md is missing.")
                success = False
        else:
            report_lines.append(
                f"[SKIP] Tier {args.tier} non-production check does not require Production GO/NO-GO human signoff."
            )
        # Use the existing registry/manifest owner; a self-consistent stale
        # receipt (or a caller-supplied SHA) must not choose its own candidate.
        candidate_errors = []
        candidate_sha = None
        try:
            registry = load_registry(REGISTRY_PATH)
            candidate_sha = validate_release(registry.get("release"), candidate_errors, ROOT)
        except (OSError, ValueError, RegistryLoadError) as exc:
            candidate_errors.append(f"canonical release registry is invalid: {exc}")
        if args.expected_sha is not None and args.expected_sha != candidate_sha:
            candidate_errors.append("--expected-sha must match the canonical release candidate")
        visual_errors = candidate_errors + validate_remote_visual_approval(
            REMOTE_VISUAL_APPROVAL_PATH,
            expected_release_sha=candidate_sha,
            tier=args.tier,
        )
        if visual_errors:
            report_lines.append("[FAIL] Package 10 authenticated remote visual approval is incomplete:")
            report_lines.extend(f"  - {error}" for error in visual_errors)
            success = False
        else:
            report_lines.append(
                "[PASS] Package 10 authenticated Cloud Run visual approval is complete."
            )

    if args.report:
        print("\n".join(report_lines))

    if not success:
        sys.exit(1)
    else:
        sys.exit(0)

if __name__ == "__main__":
    main()
