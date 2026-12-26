from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "delivery_toolchain/e2e/check_product_grade_ci_gates.py"
SPEC = importlib.util.spec_from_file_location("product_grade_ci_gates", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
GATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)


TEST_SHA = "a" * 40


def remote_visual_summary(release_sha: str = TEST_SHA) -> dict:
    return {
        "status": "approved",
        "authenticated": True,
        "canonical_html_sha256": GATE.EXPECTED_HTML_SHA,
        "release_sha": release_sha,
        "web_release_sha": release_sha,
        "api_release_sha": release_sha,
        "production_fixture_count": 0,
        "viewports": sorted(GATE.REQUIRED_VISUAL_VIEWPORTS),
        "routes": sorted(GATE.REQUIRED_VISUAL_ROUTES),
    }


def valid_remote_visual_payload(tmp_path: Path, release_sha: str = TEST_SHA) -> dict:
    """Synthetic offline PNGs only: never remote capture or human approval evidence."""
    payload = remote_visual_summary(release_sha)
    screenshots = []
    for route_index, route in enumerate(sorted(GATE.REQUIRED_VISUAL_ROUTES)):
        for viewport in sorted(GATE.REQUIRED_VISUAL_VIEWPORTS):
            image_path = tmp_path / f"synthetic-{route_index}-{viewport}.png"
            Image.new("RGB", (viewport, 12), (route_index * 30, viewport % 255, 0)).save(image_path)
            screenshots.append({
                "route": route,
                "viewport": viewport,
                "release_sha": release_sha,
                "path": image_path.name,
                "sha256": hashlib.sha256(image_path.read_bytes()).hexdigest(),
            })
    payload["screenshots"] = screenshots
    return payload


def check_payload(tmp_path: Path, payload: object, expected_sha: object = TEST_SHA) -> list[str]:
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    return GATE.validate_remote_visual_approval(approval, expected_release_sha=expected_sha)


def test_remote_visual_routes_exclude_retired_expansion_page() -> None:
    assert "/w/expansion/listings" not in GATE.REQUIRED_VISUAL_ROUTES
    assert "/operator?ws=network&tab=listings" in GATE.REQUIRED_VISUAL_ROUTES


def test_remote_visual_approval_rejects_summary_without_screenshots(tmp_path: Path) -> None:
    """Regression reproduced before the fix: these two lists used to return []."""
    errors = check_payload(tmp_path, remote_visual_summary())
    assert any("screenshots" in error for error in errors)
    assert not list(tmp_path.glob("*.png"))


def test_remote_visual_approval_requires_exact_live_release_evidence(tmp_path: Path) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    assert len(payload["screenshots"]) == 21
    assert check_payload(tmp_path, payload) == []


@pytest.mark.parametrize("replacement", [False, True])
def test_remote_visual_approval_requires_each_route_viewport_pair(tmp_path: Path, replacement: bool) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    payload["screenshots"].pop()
    if replacement:
        payload["screenshots"].append(payload["screenshots"][0].copy())
    errors = check_payload(tmp_path, payload)
    assert any("missing a required route/viewport pair" in error for error in errors)
    if replacement:
        assert any("duplicates" in error for error in errors)


@pytest.mark.parametrize("defect,expected", [
    ("missing", "missing"),
    ("checksum", "sha256 mismatch"),
    ("width", "width matching"),
    ("truncated", "unreadable or invalid"),
    ("not-image", "unreadable or invalid"),
    ("reuse-path", "reuses a screenshot path"),
    ("reuse-content", "reuses screenshot content"),
    ("outside", "inside the approval directory"),
    ("absolute", "inside the approval directory"),
    ("symlink", "inside the approval directory"),
    ("stale", "release_sha"),
    ("route", "invalid route/viewport pair"),
    ("viewport-type", "invalid route/viewport pair"),
    ("directory", "unreadable or invalid"),
])
def test_remote_visual_approval_rejects_wrong_screenshot_binding(
    tmp_path: Path, defect: str, expected: str,
) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    payload = valid_remote_visual_payload(evidence)
    first, second = payload["screenshots"][:2]
    image_path = evidence / first["path"]
    if defect == "missing":
        image_path.unlink()
    elif defect == "checksum":
        first["sha256"] = "0" * 64
    elif defect == "width":
        Image.new("RGB", (first["viewport"] + 1, 12)).save(image_path)
    elif defect == "truncated":
        image_path.write_bytes(image_path.read_bytes()[:40])
    elif defect == "not-image":
        image_path.write_text("not a screenshot")
    elif defect == "reuse-path":
        second["path"] = first["path"]
        second["sha256"] = first["sha256"]
    elif defect == "reuse-content":
        (evidence / second["path"]).write_bytes(image_path.read_bytes())
        second["sha256"] = first["sha256"]
    elif defect in {"outside", "absolute", "symlink"}:
        outside = tmp_path / "outside.png"
        outside.write_bytes(image_path.read_bytes())
        if defect == "symlink":
            image_path.unlink()
            image_path.symlink_to(outside)
        else:
            first["path"] = "../outside.png" if defect == "outside" else str(outside)
    elif defect == "stale":
        first["release_sha"] = "b" * 40
    elif defect == "route":
        first["route"] = "/retired"
    elif defect == "viewport-type":
        first["viewport"] = str(first["viewport"])
    elif defect == "directory":
        first["path"] = "."
    if defect in {"width", "truncated", "not-image"}:
        first["sha256"] = hashlib.sha256(image_path.read_bytes()).hexdigest()
    assert any(expected in error for error in check_payload(evidence, payload))


@pytest.mark.parametrize("encoding", ["compression", "palette", "rgba"])
def test_remote_visual_approval_rejects_reencoded_duplicate_pixels(
    tmp_path: Path, encoding: str,
) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    first, replacement = payload["screenshots"][0], payload["screenshots"][3]
    original_path = tmp_path / first["path"]
    replacement_path = tmp_path / replacement["path"]
    assert first["viewport"] == replacement["viewport"]
    with Image.open(original_path) as image:
        if encoding == "compression":
            image.save(replacement_path, compress_level=0)
        elif encoding == "palette":
            image.quantize().save(replacement_path)
        else:
            image.convert("RGBA").save(replacement_path)
    replacement["sha256"] = hashlib.sha256(replacement_path.read_bytes()).hexdigest()
    assert replacement["sha256"] != first["sha256"]
    with Image.open(original_path) as original, Image.open(replacement_path) as duplicate:
        assert original.size == duplicate.size
        assert original.convert("RGBA").tobytes() == duplicate.convert("RGBA").tobytes()
    errors = check_payload(tmp_path, payload)
    assert any("reuses screenshot pixels" in error for error in errors), errors


def test_remote_visual_approval_pixel_identity_includes_dimensions(tmp_path: Path) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    first, second = payload["screenshots"][:2]
    for entry, height in [(first, second["viewport"]), (second, first["viewport"])]:
        image_path = tmp_path / entry["path"]
        Image.new("RGB", (entry["viewport"], height), (0, 0, 0)).save(image_path)
        entry["sha256"] = hashlib.sha256(image_path.read_bytes()).hexdigest()
    assert check_payload(tmp_path, payload) == []


@pytest.mark.parametrize("missing_bytes", range(1, 13))
def test_remote_visual_approval_rejects_truncated_iend(
    tmp_path: Path, missing_bytes: int,
) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    first = payload["screenshots"][0]
    image_path = tmp_path / first["path"]
    image_path.write_bytes(image_path.read_bytes()[:-missing_bytes])
    first["sha256"] = hashlib.sha256(image_path.read_bytes()).hexdigest()
    errors = check_payload(tmp_path, payload)
    assert any("unreadable or invalid" in error for error in errors), errors


@pytest.mark.parametrize("defect", ["crc", "length", "trailing-chunk"])
def test_remote_visual_approval_rejects_malformed_iend(tmp_path: Path, defect: str) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    first = payload["screenshots"][0]
    image_path = tmp_path / first["path"]
    content = image_path.read_bytes()
    if defect == "crc":
        content = content[:-1] + bytes([content[-1] ^ 1])
    elif defect == "length":
        content = content[:-12] + b"\x00\x00\x00\x01" + content[-8:]
    else:
        # A second, valid IEND must not hide an incomplete first IEND.
        content = content[:-4] + content[-12:]
    image_path.write_bytes(content)
    first["sha256"] = hashlib.sha256(content).hexdigest()
    errors = check_payload(tmp_path, payload)
    assert any("unreadable or invalid" in error for error in errors), errors


@pytest.mark.parametrize("field,value,expected", [
    ("status", "pending", "status must be approved"),
    ("authenticated", False, "authenticated"),
    ("canonical_html_sha256", "0" * 64, "wrong Package 10 HTML"),
    ("release_sha", "a13a1075", "40-character SHA"),
    ("web_release_sha", "b" * 40, "web_release_sha"),
    ("api_release_sha", "b" * 40, "api_release_sha"),
    ("production_fixture_count", 1, "zero production fixtures"),
    ("production_fixture_count", False, "zero production fixtures"),
    ("production_fixture_count", 0.0, "zero production fixtures"),
    ("viewports", None, "required viewport"),
    ("viewports", [1440], "required viewport"),
    ("routes", None, "required route"),
    ("routes", ["/operator"], "required route"),
    ("screenshots", None, "all 21"),
    ("screenshots", [], "missing a required route/viewport pair"),
    ("screenshots", [None], "must be an object"),
])
def test_remote_visual_approval_rejects_local_or_incomplete_evidence(
    tmp_path: Path, field: str, value: object, expected: str,
) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    payload[field] = value
    assert any(expected in error for error in check_payload(tmp_path, payload))


@pytest.mark.parametrize("expected_sha", [None, "short", "b" * 40])
def test_remote_visual_approval_requires_external_candidate(tmp_path: Path, expected_sha: object) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    assert any("candidate" in error for error in check_payload(tmp_path, payload, expected_sha))


@pytest.mark.parametrize("raw", ["[]", "null", '"text"', "{broken"])
def test_remote_visual_approval_rejects_malformed_artifact(tmp_path: Path, raw: str) -> None:
    approval = tmp_path / "approval.json"
    approval.write_text(raw, encoding="utf-8")
    assert GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA)


def test_remote_visual_approval_rejects_missing_artifact(tmp_path: Path) -> None:
    assert GATE.validate_remote_visual_approval(tmp_path / "absent.json", expected_release_sha=TEST_SHA)


@pytest.mark.parametrize("defect,expected", [
    ("none", "[PASS] Package 10 authenticated Cloud Run visual approval is complete"),
    ("stale", "canonical release candidate"),
    ("expected-sha", "--expected-sha"),
    ("manifest", "release manifest"),
    ("registry-missing", "missing release gate registry"),
    ("registry-malformed", "JSON object"),
    ("receipt-missing", "approval artifact is missing"),
    ("summary-only", "screenshots"),
    ("conditional-go", "does not authorize release"),
])
def test_strict_cli_binds_registry_manifest_and_refuses_incomplete_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
    defect: str, expected: str,
) -> None:
    # Real canonical manifest loader, not a fake SHA source. All receipt/GO
    # inputs here are isolated synthetic fixtures, never release evidence.
    registry = json.loads(GATE.REGISTRY_PATH.read_text(encoding="utf-8"))
    candidate_sha = registry["release"]["candidate_sha"]
    registry_path = tmp_path / "registry.json"
    approval = tmp_path / "approval.json"
    go = tmp_path / "go.md"
    release_sha = "b" * 40 if defect == "stale" else candidate_sha
    payload = valid_remote_visual_payload(tmp_path, release_sha)
    if defect == "summary-only":
        payload.pop("screenshots")
    if defect != "receipt-missing":
        approval.write_text(json.dumps(payload), encoding="utf-8")
    if defect == "manifest":
        registry["release"]["manifest_digest"] = "sha256:" + "0" * 64
    if defect == "registry-malformed":
        registry = []
    if defect != "registry-missing":
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
    go.write_text(_go_record("go pending approval" if defect == "conditional-go" else "go", "approved"))
    monkeypatch.setattr(GATE, "REGISTRY_PATH", registry_path)
    monkeypatch.setattr(GATE, "REMOTE_VISUAL_APPROVAL_PATH", approval)
    monkeypatch.setattr(GATE, "RELEASE_GO_PATH", go)
    args = [str(SCRIPT_PATH), "--require-go", "--report"]
    if defect == "expected-sha":
        args += ["--expected-sha", "b" * 40]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as result:
        GATE.main()
    output = capsys.readouterr().out
    assert result.value.code == (0 if defect == "none" else 1), output
    assert expected in output


def _go_record(status: str, final: str) -> str:
    return (
        "# Product Release Go/No-Go\n\n"
        f"Decision status: {status}  \n"
        "Decision owner: Human/Ops  \n\n"
        "| Item | Requirement | Status |\n|---|---|---|\n"
        f"| Final decision recorded | Human/Ops writes approved / approved-with-actions / rejected | {final} |\n"
    )


def test_release_go_requires_structured_unconditional_human_approval() -> None:
    authorized, reason = GATE.evaluate_release_go_decision(_go_record("go", "approved"))
    assert authorized, reason
    authorized, _ = GATE.evaluate_release_go_decision(
        _go_record("GO for production", "approved-with-actions")
    )
    assert authorized


def test_release_go_rejects_go_substrings_and_non_final_decisions() -> None:
    rejected = [
        _go_record("NO-GO", "rejected"),
        _go_record("no go", "approved"),
        _go_record("conditional go for deterministic product E2E", "pending-human"),
        _go_record("go", "pending-human"),
        _go_record("blocked pending sign-off", "approved"),
        _go_record("go pending production authorization", "approved-with-actions"),
        _go_record("go, subject to Human/Ops sign-off", "approved"),
        _go_record("approved except staging", "approved"),
        "# Product Release Go/No-Go\n\nThis document mentions go many times but records nothing.\n",
    ]
    for text in rejected:
        authorized, reason = GATE.evaluate_release_go_decision(text)
        assert not authorized, (text, reason)


def test_current_release_record_does_not_authorize_release() -> None:
    authorized, reason = GATE.evaluate_release_go_decision(
        GATE.RELEASE_GO_PATH.read_text(encoding="utf-8")
    )
    assert not authorized
    assert "conditional" in reason


def _tier1_automated_payload(tmp_path: Path, release_sha: str = TEST_SHA, *, include_intake: bool = False) -> dict:
    payload = valid_remote_visual_payload(tmp_path, release_sha)
    payload["status"] = "automated_approved"
    payload["automated_checks"] = {
        "authenticated_business_role": True,
        "console_errors": 0,
        "http_errors": 0,
        "horizontal_overflow_count": 0,
    }
    payload["defects"] = []
    payload["actor_roles"] = ["operations_manager"]
    payload["release_identity_observation"] = {
        "http_status": 200, "api_release_sha": "observed", "web_release_sha": "observed",
    }
    for screenshot in payload["screenshots"]:
        screenshot.update(
            console_error_count=0, console_errors=[], http_error_count=0, http_errors=[],
            has_horizontal_overflow=False, overflow_px=0,
        )
    if not include_intake:
        payload["routes"] = [r for r in payload["routes"] if r != "/intake/:intakeId"]
        payload["screenshots"] = [s for s in payload["screenshots"] if s["route"] != "/intake/:intakeId"]
        payload["na_routes"] = [
            {"route": "/intake/:intakeId", "reason": "0 readable intake cases in Staging"}
        ]
    return payload


HTTP_503 = {"status": 503, "url": "https://staging.example.test/api/v1/operator/network-scoring?region=north"}


@pytest.mark.parametrize("tier", ["tier0", "tier1"])
@pytest.mark.parametrize("change,expected", [
    # Dirty observations under a summary that still claims zero.
    ({"console_errors": ["boom"], "console_error_count": 1}, "console_errors is 0 but the screenshots recorded 1"),
    ({"http_errors": [HTTP_503], "http_error_count": 1}, "http_errors is 0 but the screenshots recorded 1"),
    ({"has_horizontal_overflow": True, "overflow_px": 9}, "overflow_count is 0 but the screenshots recorded 1"),
    # Per-slot counts that disagree with their own records.
    ({"console_errors": ["boom"]}, "console_error_count must equal"),
    ({"http_errors": [HTTP_503]}, "http_error_count must equal"),
    ({"console_error_count": 1}, "console_error_count must equal"),
    ({"http_error_count": False}, "http_error_count must equal"),
    # Contradicting or mistyped observations.
    ({"overflow_px": 9}, "contradicts overflow_px"),
    ({"has_horizontal_overflow": True}, "contradicts overflow_px"),
    ({"overflow_px": "0"}, "overflow_px must be a non-negative integer"),
    ({"has_horizontal_overflow": 0}, "has_horizontal_overflow must be a boolean"),
    ({"console_errors": 0}, "console_errors must be a list of strings"),
    ({"console_errors": [None]}, "console_errors must be a list of strings"),
    ({"http_errors": {}}, "http_errors must be a list of objects"),
    ({"http_errors": [503], "http_error_count": 1}, "integer status >= 400 and a url"),
    # Missing evidence is not clean evidence.
    ({"console_errors": ...}, "console_errors must be a list of strings"),
    ({"http_errors": ...}, "http_errors must be a list of objects"),
    ({"overflow_px": ...}, "overflow_px must be a non-negative integer"),
    ({"has_horizontal_overflow": ...}, "has_horizontal_overflow must be a boolean"),
    ({"console_error_count": ...}, "console_error_count must equal"),
    ({"http_error_count": ...}, "http_error_count must equal"),
])
def test_automated_approval_requires_clean_consistent_slot_evidence(
    tmp_path: Path, tier: str, change: dict, expected: str,
) -> None:
    payload = _tier1_automated_payload(tmp_path)
    shot = payload["screenshots"][-1]
    for field, value in change.items():
        if value is ...:
            del shot[field]
        else:
            shot[field] = value
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    errors = GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA, tier=tier)
    assert any(expected in error for error in errors), errors


def test_human_approval_requirements_are_unchanged_by_automated_checks(tmp_path: Path) -> None:
    """``approved`` stays a separate human verdict; it is never recast as an automated pass."""
    payload = valid_remote_visual_payload(tmp_path)
    assert check_payload(tmp_path, payload) == []
    payload["status"] = "automated_approved"
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    errors = GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA, tier="tier1")
    assert "automated_approved receipt must include automated_checks" in errors
    assert any("console_errors must be a list of strings" in error for error in errors)


def test_tier1_automated_approval_accepts_18_core_pngs_with_intake_na(tmp_path: Path) -> None:
    payload = _tier1_automated_payload(tmp_path)
    assert len(payload["screenshots"]) == 18
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    assert GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA, tier="tier1") == []


@pytest.mark.parametrize("mutator,expected", [
    (lambda p: p.pop("automated_checks"), "automated_checks"),
    (lambda p: p["automated_checks"].__setitem__("console_errors", 1), "console_errors"),
    (lambda p: p["automated_checks"].__setitem__("console_errors", False), "console_errors must be integer 0"),
    (lambda p: p["automated_checks"].__setitem__("http_errors", 1), "http_errors must be integer 0"),
    (lambda p: p["automated_checks"].pop("http_errors"), "http_errors must be integer 0"),
    (lambda p: p.pop("defects"), "empty defects list"),
    (lambda p: p.__setitem__("defects", ["recorded defect"]), "empty defects list"),
    (lambda p: p.pop("actor_roles"), "must record actor_roles"),
    (lambda p: p.__setitem__("actor_roles", [["operations_manager"]]), "must record actor_roles"),
    (lambda p: p.__setitem__("actor_roles", ["superuser"]), "unknown roles"),
    (lambda p: p["actor_roles"].append("platform_admin"), "must not include a non-business"),
    (lambda p: p.pop("release_identity_observation"), "release_identity_observation"),
    (lambda p: p["release_identity_observation"].__setitem__("http_status", 504), "release_identity_observation"),
    (lambda p: p["release_identity_observation"].__setitem__("web_release_sha", "unobserved"),
     "release_identity_observation"),
    (lambda p: p["automated_checks"].__setitem__("horizontal_overflow_count", 1), "horizontal_overflow_count"),
    (lambda p: p["automated_checks"].__setitem__("authenticated_business_role", False), "authenticated_business_role"),
    (lambda p: p.__setitem__("na_routes", [{"route": "/operator", "reason": "core route"}]), "not eligible for N/A"),
    (lambda p: p.__setitem__("na_routes", [{"route": "/intake/:intakeId", "reason": "  "}]), "non-empty reason"),
])
def test_tier1_automated_approval_enforces_checks_and_na_route_bounds(tmp_path: Path, mutator, expected: str) -> None:
    payload = _tier1_automated_payload(tmp_path)
    mutator(payload)
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    errors = GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA, tier="tier1")
    assert any(expected in error for error in errors), errors


def test_tier2_rejects_automated_approved_and_na_routes_even_if_payload_claims_tier1(tmp_path: Path) -> None:
    payload = _tier1_automated_payload(tmp_path)
    payload["acceptance_tier"] = "tier1"
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(payload), encoding="utf-8")
    errors = GATE.validate_remote_visual_approval(approval, expected_release_sha=TEST_SHA, tier="tier2")
    assert any("status must be approved" in error for error in errors), errors
    assert any("na_routes are not permitted" in error for error in errors), errors


@pytest.mark.parametrize("http_errors", [[], [HTTP_503]], ids=["clean", "http-503-under-zero-summary"])
def test_cli_require_go_tier1_skips_production_go_and_validates_visual_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, http_errors: list,
) -> None:
    registry = json.loads(GATE.REGISTRY_PATH.read_text(encoding="utf-8"))
    candidate_sha = registry["release"]["candidate_sha"]
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    approval = tmp_path / "approval.json"
    payload = _tier1_automated_payload(tmp_path, candidate_sha)
    payload["screenshots"][0].update(http_errors=http_errors, http_error_count=len(http_errors))
    approval.write_text(json.dumps(payload), encoding="utf-8")
    go = tmp_path / "go.md"
    go.write_text(_go_record("conditional go for staging", "pending-human"), encoding="utf-8")
    monkeypatch.setattr(GATE, "REGISTRY_PATH", registry_path)
    monkeypatch.setattr(GATE, "REMOTE_VISUAL_APPROVAL_PATH", approval)
    monkeypatch.setattr(GATE, "RELEASE_GO_PATH", go)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--require-go", "--tier", "tier1", "--report"])
    with pytest.raises(SystemExit) as result:
        GATE.main()
    output = capsys.readouterr().out
    assert result.value.code == (1 if http_errors else 0), output
    assert "[SKIP] Tier tier1" in output
    if http_errors:
        assert "automated_checks.http_errors is 0 but the screenshots recorded 1" in output
    else:
        assert "[PASS] Package 10 authenticated Cloud Run visual approval is complete." in output


def test_aliased_radar_and_listings_routes_allow_identical_pixels_at_same_viewport(tmp_path: Path) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    by_pair = {(s["route"], s["viewport"]): s for s in payload["screenshots"]}
    radar = by_pair[("/operator?ws=network&tab=radar", 1024)]
    listings = by_pair[("/operator?ws=network&tab=listings", 1024)]
    listings_path = tmp_path / listings["path"]
    listings_path.write_bytes((tmp_path / radar["path"]).read_bytes())
    listings["sha256"] = radar["sha256"]
    assert check_payload(tmp_path, payload) == []

    # Reusing the same file path between aliased routes is still forbidden.
    listings["path"] = radar["path"]
    errors = check_payload(tmp_path, payload)
    assert any("reuses a screenshot path" in error for error in errors), errors


def test_aliased_routes_still_reject_pixel_reuse_across_viewports_or_other_routes(tmp_path: Path) -> None:
    payload = valid_remote_visual_payload(tmp_path)
    by_pair = {(s["route"], s["viewport"]): s for s in payload["screenshots"]}
    # Non-aliased routes at the same viewport must remain distinct.
    op = by_pair[("/operator", 1024)]
    store = by_pair[("/operator?ws=store", 1024)]
    (tmp_path / store["path"]).write_bytes((tmp_path / op["path"]).read_bytes())
    store["sha256"] = op["sha256"]
    errors = check_payload(tmp_path, payload)
    assert any("reuses screenshot content" in error for error in errors), errors
    assert any("reuses screenshot pixels" in error for error in errors), errors

    # Same aliased routes at different viewports must remain distinct.
    payload2 = valid_remote_visual_payload(tmp_path)
    by_pair2 = {(s["route"], s["viewport"]): s for s in payload2["screenshots"]}
    r1024 = by_pair2[("/operator?ws=network&tab=radar", 1024)]
    l1440 = by_pair2[("/operator?ws=network&tab=listings", 1440)]
    (tmp_path / l1440["path"]).write_bytes((tmp_path / r1024["path"]).read_bytes())
    l1440["sha256"] = r1024["sha256"]
    errors2 = check_payload(tmp_path, payload2)
    assert any("width matching" in error for error in errors2), errors2
    assert any("reuses screenshot content" in error for error in errors2), errors2
