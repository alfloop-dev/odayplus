"""Fail-closed tests for the tier1 visual approval receipt builder.

Synthetic samples only. The defect sample reproduces the recorded Staging
audit of 2026-12-20 (ODP-P10-REMOTE-VISUAL-APPROVAL-001): slots 9-14 (the
network radar/listings routes) each carry one console error caused by
``/api/v1/operator/network-scoring`` returning 503, and
``/api/v1/platform/release-identity`` returned 504, so VDC-005 has null SHAs.
The hand-filled receipt declared ``console_errors=0`` and observed SHAs for
that same run; the builder must not.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
BUILDER_PATH = ROOT / "delivery_toolchain/e2e/build_visual_approval_receipt.py"
GATE_PATH = ROOT / "delivery_toolchain/e2e/check_product_grade_ci_gates.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILDER = _load("build_visual_approval_receipt", BUILDER_PATH)
GATE = _load("product_grade_ci_gates_for_builder", GATE_PATH)

CANDIDATE = "c5ace8df081bad585bdd837aecd5b87a5a8dd274"
BASE_URL = "https://console-staging.example.test"
ROUTE_ORDER = [
    ("operator", "/operator"),
    ("store", "/operator?ws=store"),
    ("growth", "/operator?ws=growth"),
    ("network-radar", "/operator?ws=network&tab=radar"),
    ("network-listings", "/operator?ws=network&tab=listings"),
    ("govern", "/operator?ws=govern"),
]
VIEWPORTS = (390, 1024, 1440)
NETWORK_SLOTS = range(9, 15)
SCORING_503_CONSOLE = "Failed to load resource: the server responded with a status of 503 ()"
SCORING_503_HTTP = {"status": 503, "url": f"{BASE_URL}/api/v1/operator/network-scoring"}

# Every top-level key the builder may emit. Anything else (a hand-filled note,
# a tier2/human sign-off field) is a regression.
DERIVED_KEYS = {
    "status", "acceptance_tier", "defects", "generator", "inputs",
    "audit_recorded_at_utc", "audit_environment", "audit_base_url",
    "authenticated", "actor", "actor_roles", "canonical_html_sha256",
    "release_sha", "web_release_sha", "api_release_sha", "release_identity_observation",
    "production_fixture_count", "viewports", "routes", "na_routes",
    "automated_checks", "screenshots",
}


def _write_png(path: Path, width: int, shade: int) -> str:
    Image.new("RGB", (width, 4), (shade, 255 - shade, (shade * 7) % 256)).save(path, format="PNG")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def clean_audit(directory: Path) -> dict[str, Any]:
    """18 clean slots, served release identity, no intake case discovered."""
    slots = []
    for route_index, (key, route) in enumerate(ROUTE_ORDER):
        for viewport_index, viewport in enumerate(VIEWPORTS):
            file_name = f"{key}_{viewport}px.png"
            digest = _write_png(directory / file_name, viewport, route_index * 30 + viewport_index * 9 + 1)
            slots.append({
                "route_key": key,
                "route_path": route,
                "width_px": viewport,
                "png_width": viewport,
                "file_name": file_name,
                "sha256": digest,
                "final_url": f"{BASE_URL}{route}",
                "scroll_width": viewport,
                "inner_width": viewport,
                "overflow_px": 0,
                "has_horizontal_overflow": False,
                "console_errors": [],
                "http_errors": [],
            })
    return {
        "recorded_at_utc": "2026-12-20T14:15:00.109Z",
        "environment": "staging-synthetic",
        "base_url": BASE_URL,
        "expected_release_sha": CANDIDATE,
        "release_identity": {
            "status": 200,
            "body": {"release_sha": CANDIDATE, "web_release_sha": CANDIDATE, "release_profile": "full"},
        },
        "business_account": {
            "ok": True,
            "username": "stg-p10-ops-synthetic",
            "roles": ["operations_manager", "marketing_manager", "expansion_user", "site_reviewer", "executive"],
        },
        "bootstrap_check": {"status": 200},
        "production_fixture_count": 0,
        "fixture_marker_hits": [],
        "discovered_intake_case": {"links": []},
        "slots": slots,
        "vdc": {
            "vdc_005_version_check": {
                "expected_sha": CANDIDATE,
                "api_release_sha": CANDIDATE,
                "web_release_sha": CANDIDATE,
                "release_profile": "full",
            }
        },
    }


def add_scoring_503(
    audit: dict[str, Any], *, console: bool = True, http: dict[str, Any] | None = SCORING_503_HTTP
) -> dict[str, Any]:
    for index in NETWORK_SLOTS:
        if console:
            audit["slots"][index]["console_errors"] = [SCORING_503_CONSOLE]
        if http is not None:
            audit["slots"][index]["http_errors"] = [dict(http)]
    return audit


def add_overflow(audit: dict[str, Any], index: int = 3, pixels: int = 40) -> dict[str, Any]:
    slot = audit["slots"][index]
    slot.update(
        scroll_width=slot["inner_width"] + pixels, overflow_px=pixels, has_horizontal_overflow=True
    )
    return audit


def release_identity_504(audit: dict[str, Any]) -> dict[str, Any]:
    audit["release_identity"] = {
        "status": 504,
        "body": {"error": {"code": "WEB_API_UPSTREAM_TIMEOUT", "summary": "timed out", "retryable": True}},
    }
    audit["vdc"]["vdc_005_version_check"].update(
        {"api_release_sha": None, "web_release_sha": None, "release_profile": None}
    )
    return audit


def recorded_defect_audit(directory: Path) -> dict[str, Any]:
    return release_identity_504(add_scoring_503(clean_audit(directory)))


def run_builder(directory: Path, audit: dict[str, Any] | str) -> tuple[int, Path, dict[str, Any] | None]:
    audit_path = directory / "staging-business-visual-audit.json"
    audit_path.write_text(audit if isinstance(audit, str) else json.dumps(audit), encoding="utf-8")
    output = directory / "tier1-visual-approval-receipt.json"
    code = BUILDER.main(["--audit", str(audit_path), "--output", str(output)])
    receipt = json.loads(output.read_text(encoding="utf-8")) if output.exists() else None
    return code, output, receipt


REJECTED_STATUS_ERROR = "remote visual approval status must be approved or automated_approved"


def tier1_errors(output: Path) -> list[str]:
    return GATE.validate_remote_visual_approval(output, expected_release_sha=CANDIDATE, tier="tier1")


def tier1_errors_if_status_hand_flipped(output: Path, **checks: Any) -> list[str]:
    """Hand-editing a rejected receipt's status (and summary) must not rescue it."""
    receipt = json.loads(output.read_text(encoding="utf-8"))
    receipt["status"] = "automated_approved"
    receipt["automated_checks"].update(checks)
    output.write_text(json.dumps(receipt), encoding="utf-8")
    return tier1_errors(output)


DEFECTS_ERROR = "automated_approved receipt must record an empty defects list"


def slot_errors(kinds: list[str], indexes=NETWORK_SLOTS) -> list[str]:
    return [f"remote visual screenshots[{index}] recorded 1 {kind}" for index in indexes for kind in kinds]


def test_clean_audit_yields_receipt_the_existing_tier1_validator_accepts(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, clean_audit(tmp_path))

    assert code == BUILDER.EXIT_CLEAN
    assert receipt["status"] == "automated_approved"
    assert receipt["defects"] == []
    assert receipt["na_routes"] == [
        {"route": "/intake/:intakeId", "reason": "raw audit discovered_intake_case.links is empty: 0 readable intake cases"}
    ]
    assert tier1_errors(output) == []
    # tier1 automation never stands in for the tier2 Production approval.
    assert GATE.validate_remote_visual_approval(output, expected_release_sha=CANDIDATE, tier="tier2")


def test_recorded_staging_defects_fail_closed_with_per_slot_counts(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, recorded_defect_audit(tmp_path))

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["status"] == "automated_rejected"
    per_slot = [shot["console_error_count"] for shot in receipt["screenshots"]]
    assert per_slot == [1 if index in NETWORK_SLOTS else 0 for index in range(18)]
    for index in NETWORK_SLOTS:
        shot = receipt["screenshots"][index]
        assert shot["route"] in {"/operator?ws=network&tab=radar", "/operator?ws=network&tab=listings"}
        assert shot["console_errors"] == [SCORING_503_CONSOLE]
        assert shot["http_errors"] == [SCORING_503_HTTP]
    assert receipt["automated_checks"]["console_errors"] == 6
    assert receipt["automated_checks"]["http_errors"] == 6
    assert [shot["http_error_count"] for shot in receipt["screenshots"]] == per_slot

    assert receipt["web_release_sha"] is None
    assert receipt["api_release_sha"] is None
    assert receipt["release_identity_observation"] == {
        "http_status": 504,
        "error_code": "WEB_API_UPSTREAM_TIMEOUT",
        "api_release_sha": "unobserved",
        "web_release_sha": "unobserved",
    }
    assert {shot["release_sha"] for shot in receipt["screenshots"]} == {None}

    errors = tier1_errors(output)
    assert REJECTED_STATUS_ERROR in errors
    assert "remote visual web_release_sha must match release_sha" in errors
    assert "remote visual screenshots[9] release_sha must match the canonical release candidate" in errors
    errors = tier1_errors_if_status_hand_flipped(output)
    assert "automated_checks.console_errors must be integer 0" in errors
    assert "remote visual web_release_sha must match release_sha" in errors
    assert "remote visual api_release_sha must match release_sha" in errors


CONSOLE, HTTP = "console error(s)", "HTTP error response(s)"
SCORING_URL = f"{BASE_URL}/api/v1/operator/network-scoring"
HTTP_ERROR_FORMATS = [
    # The 2026-12-20 audit recorded status/url only.
    pytest.param(SCORING_503_HTTP, id="recorded-status-url"),
    # capture_visual_audit.mjs records these fields, keeping any query string.
    pytest.param(
        {
            "method": "GET",
            "path": "/api/v1/operator/network-scoring?region=north&next=/operator",
            "url": f"{SCORING_URL}?region=north&next=/operator",
            "status": 503,
            "correlation_id": "corr-synthetic",
        },
        id="capture-tool-with-query",
    ),
    pytest.param({"status": 404, "url": "https://cdn.example.test/font.woff2?v=2"}, id="other-origin-4xx"),
]


@pytest.mark.parametrize("http", HTTP_ERROR_FORMATS)
@pytest.mark.parametrize("console", [False, True], ids=["http-only", "console-and-http"])
def test_http_errors_reject_with_or_without_console_errors(
    tmp_path: Path, console: bool, http: dict[str, Any]
) -> None:
    code, output, receipt = run_builder(
        tmp_path, add_scoring_503(clean_audit(tmp_path), console=console, http=http)
    )
    kinds = [CONSOLE, HTTP] if console else [HTTP]

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["status"] == "automated_rejected"
    assert receipt["web_release_sha"] == receipt["api_release_sha"] == CANDIDATE
    assert receipt["automated_checks"] == {
        "authenticated_business_role": True,
        "console_errors": 6 if console else 0,
        "http_errors": 6,
        "horizontal_overflow_count": 0,
    }
    assert [shot["http_errors"] for shot in receipt["screenshots"]] == [
        [http] if index in NETWORK_SLOTS else [] for index in range(18)
    ]
    assert receipt["defects"] == [
        f"{route} @{viewport} recorded 1 {kind}"
        for _, route in ROUTE_ORDER[3:5] for viewport in VIEWPORTS for kind in kinds
    ]
    assert tier1_errors(output) == [REJECTED_STATUS_ERROR]
    # Status and every summary total edited, six slots of evidence kept.
    assert tier1_errors_if_status_hand_flipped(output, console_errors=0, http_errors=0) == [
        DEFECTS_ERROR,
        *slot_errors(kinds),
        *(["automated_checks.console_errors is 0 but the screenshots recorded 6"] if console else []),
        "automated_checks.http_errors is 0 but the screenshots recorded 6",
    ]


def test_console_errors_alone_fail_closed(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, add_scoring_503(clean_audit(tmp_path), http=None))

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["status"] == "automated_rejected"
    assert receipt["automated_checks"]["http_errors"] == 0
    assert tier1_errors(output) == [REJECTED_STATUS_ERROR]
    # An honest non-zero summary does not pass either.
    assert tier1_errors_if_status_hand_flipped(output) == [
        DEFECTS_ERROR, *slot_errors([CONSOLE]), "automated_checks.console_errors must be integer 0",
    ]
    assert tier1_errors_if_status_hand_flipped(output, console_errors=0) == [
        DEFECTS_ERROR, *slot_errors([CONSOLE]),
        "automated_checks.console_errors is 0 but the screenshots recorded 6",
    ]


def test_horizontal_overflow_alone_fails_closed(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, add_overflow(clean_audit(tmp_path)))

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["defects"] == ["/operator?ws=store @390 recorded 1 horizontal overflow"]
    assert receipt["automated_checks"]["horizontal_overflow_count"] == 1
    assert tier1_errors(output) == [REJECTED_STATUS_ERROR]
    assert tier1_errors_if_status_hand_flipped(output, horizontal_overflow_count=0) == [
        DEFECTS_ERROR, *slot_errors(["horizontal overflow"], [3]),
        "automated_checks.horizontal_overflow_count is 0 but the screenshots recorded 1",
    ]


def test_vdc_005_null_release_sha_alone_fails_closed(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, release_identity_504(clean_audit(tmp_path)))

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["status"] == "automated_rejected"
    assert receipt["automated_checks"]["console_errors"] == 0
    assert receipt["web_release_sha"] is None and receipt["api_release_sha"] is None
    assert "api_release_sha is unobserved in the release-identity response" in receipt["defects"]
    assert "web_release_sha is unobserved in the release-identity response" in receipt["defects"]
    assert REJECTED_STATUS_ERROR in tier1_errors(output)
    errors = tier1_errors_if_status_hand_flipped(output)
    assert "remote visual web_release_sha must match release_sha" in errors
    assert "remote visual api_release_sha must match release_sha" in errors


def test_release_sha_comes_only_from_the_release_identity_response(tmp_path: Path) -> None:
    audit = clean_audit(tmp_path)
    # A 200 that does not serve the web SHA stays unobserved; the audit's
    # expected_release_sha must never be copied into the observed fields.
    del audit["release_identity"]["body"]["web_release_sha"]
    audit["vdc"]["vdc_005_version_check"]["web_release_sha"] = None
    code, _, receipt = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["api_release_sha"] == CANDIDATE
    assert receipt["web_release_sha"] is None
    assert receipt["release_identity_observation"]["web_release_sha"] == "unobserved"


@pytest.mark.parametrize("field", ["api_release_sha", "web_release_sha"])
def test_vdc_005_contradicting_release_identity_is_refused(tmp_path: Path, field: str) -> None:
    audit = release_identity_504(clean_audit(tmp_path))
    audit["vdc"]["vdc_005_version_check"][field] = CANDIDATE
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_missing_slot_fails_closed_without_writing(tmp_path: Path) -> None:
    audit = recorded_defect_audit(tmp_path)
    del audit["slots"][9]
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_malformed_json_fails_closed_without_writing(tmp_path: Path) -> None:
    text = json.dumps(recorded_defect_audit(tmp_path))
    code, output, _ = run_builder(tmp_path, text[: len(text) // 2])

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_refusal_leaves_a_prior_receipt_untouched(tmp_path: Path) -> None:
    output = tmp_path / "tier1-visual-approval-receipt.json"
    output.write_text('{"prior": true}\n', encoding="utf-8")
    code, _, _ = run_builder(tmp_path, "{not json")

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert output.read_text(encoding="utf-8") == '{"prior": true}\n'


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda slot: slot.pop("console_errors"), id="console-errors-missing"),
        pytest.param(lambda slot: slot.update(console_errors=0), id="console-errors-count-not-records"),
        pytest.param(lambda slot: slot.update(console_errors=[{"text": "x"}]), id="console-errors-non-string"),
        pytest.param(lambda slot: slot.pop("http_errors"), id="http-errors-missing"),
        pytest.param(lambda slot: slot.update(http_errors=0), id="http-errors-count-not-records"),
        pytest.param(lambda slot: slot.update(http_errors=["503"]), id="http-errors-non-object"),
        pytest.param(lambda slot: slot["http_errors"][0].pop("status"), id="http-error-status-missing"),
        pytest.param(lambda slot: slot["http_errors"][0].update(status="503"), id="http-error-status-text"),
        pytest.param(lambda slot: slot["http_errors"][0].update(status=200), id="http-error-status-success"),
        pytest.param(lambda slot: slot["http_errors"][0].pop("url"), id="http-error-url-missing"),
        pytest.param(lambda slot: slot.update(has_horizontal_overflow=0), id="overflow-not-bool"),
        pytest.param(lambda slot: slot.pop("has_horizontal_overflow"), id="overflow-flag-missing"),
        pytest.param(lambda slot: slot.pop("overflow_px"), id="overflow-px-missing"),
        pytest.param(lambda slot: slot.update(overflow_px=-1), id="overflow-px-negative"),
        pytest.param(lambda slot: slot.update(overflow_px=False), id="overflow-px-bool"),
        pytest.param(lambda slot: slot.update(overflow_px=40), id="overflow-px-without-flag"),
        pytest.param(lambda slot: slot.update(has_horizontal_overflow=True), id="overflow-flag-without-px"),
        pytest.param(lambda slot: slot.update(scroll_width=430), id="overflow-hidden-by-scroll-width"),
        pytest.param(
            lambda slot: slot.update(scroll_width=430, inner_width=430), id="overflow-hidden-by-inner-width"
        ),
        pytest.param(lambda slot: slot.pop("scroll_width"), id="scroll-width-missing"),
        pytest.param(lambda slot: slot.update(width_px=768), id="unexpected-viewport"),
        pytest.param(lambda slot: slot.update(sha256="0" * 64), id="screenshot-hash-mismatch"),
        pytest.param(lambda slot: slot.update(file_name="../escape.png"), id="screenshot-path-escape"),
        pytest.param(lambda slot: slot.update(file_name="absent.png"), id="screenshot-missing"),
    ],
)
def test_malformed_slot_records_fail_closed(tmp_path: Path, mutate) -> None:
    audit = recorded_defect_audit(tmp_path)
    mutate(audit["slots"][9])
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_duplicate_slot_fails_closed(tmp_path: Path) -> None:
    audit = clean_audit(tmp_path)
    audit["slots"].append(copy.deepcopy(audit["slots"][0]))
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_discovered_intake_case_requires_intake_slots(tmp_path: Path) -> None:
    audit = clean_audit(tmp_path)
    audit["discovered_intake_case"]["links"] = [f"{BASE_URL}/intake/case-1"]
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_intake_na_requires_an_empty_discovery_record(tmp_path: Path) -> None:
    audit = clean_audit(tmp_path)
    audit["discovered_intake_case"]["cases"] = [{"case_id": "case-1"}]
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


@pytest.mark.parametrize(
    "route,expected_code",
    [
        ("/intake/case-1", 0),
        ("/intake/case-1?intakeKind=canonical", 0),
        ("/intake/case-1?intakeKind=canonical&returnTo=/operator", 0),
        ("/intake/?intakeKind=canonical", 2),
        ("/intake/case-1/history", 2),
    ],
)
def test_intake_slots_accept_query_strings_but_need_a_case_id(
    tmp_path: Path, route: str, expected_code: int
) -> None:
    audit = clean_audit(tmp_path)
    audit["discovered_intake_case"]["links"] = [f"{BASE_URL}{route}"]
    for viewport in VIEWPORTS:
        slot = copy.deepcopy(next(slot for slot in audit["slots"] if slot["width_px"] == viewport))
        file_name = f"intake_{viewport}px.png"
        slot.update(
            route_path=route, file_name=file_name,
            sha256=_write_png(tmp_path / file_name, viewport, 230 + VIEWPORTS.index(viewport)),
        )
        audit["slots"].append(slot)
    code, output, receipt = run_builder(tmp_path, audit)

    assert code == expected_code
    if expected_code == 0:
        assert receipt["na_routes"] == []
        assert len(receipt["screenshots"]) == 21
        assert tier1_errors(output) == []
    else:
        assert not output.exists()


@pytest.mark.parametrize("count,hits", [(0, [{"marker": "x"}]), (1, [])])
def test_fixture_count_contradicting_its_hits_is_refused(tmp_path: Path, count: int, hits: list) -> None:
    audit = clean_audit(tmp_path)
    audit.update(production_fixture_count=count, fixture_marker_hits=hits)
    code, output, _ = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_INVALID_INPUT
    assert not output.exists()


def test_platform_admin_actor_is_rejected(tmp_path: Path) -> None:
    audit = clean_audit(tmp_path)
    audit["business_account"]["roles"].append("platform_admin")
    code, output, receipt = run_builder(tmp_path, audit)

    assert code == BUILDER.EXIT_REJECTED
    assert receipt["automated_checks"]["authenticated_business_role"] is False
    assert tier1_errors(output) == [REJECTED_STATUS_ERROR]
    role_error = "actor_roles must not include a non-business (platform admin) role"
    assert tier1_errors_if_status_hand_flipped(output) == [
        DEFECTS_ERROR, role_error, "automated_checks.authenticated_business_role must be true",
    ]
    assert tier1_errors_if_status_hand_flipped(output, authenticated_business_role=True) == [
        DEFECTS_ERROR, role_error,
    ]


def test_hand_filled_release_shas_contradict_the_recorded_504(tmp_path: Path) -> None:
    _, output, receipt = run_builder(tmp_path, release_identity_504(clean_audit(tmp_path)))
    receipt.update(
        status="automated_approved", defects=[], web_release_sha=CANDIDATE, api_release_sha=CANDIDATE
    )
    for shot in receipt["screenshots"]:
        shot["release_sha"] = CANDIDATE
    output.write_text(json.dumps(receipt), encoding="utf-8")

    assert tier1_errors(output) == [
        "release_identity_observation must record HTTP 200 with api and web release SHAs observed"
    ]


def test_receipt_records_inputs_and_carries_no_manual_or_tier2_fields(tmp_path: Path) -> None:
    code, output, receipt = run_builder(tmp_path, recorded_defect_audit(tmp_path))
    audit_path = tmp_path / "staging-business-visual-audit.json"

    assert code == BUILDER.EXIT_REJECTED
    assert set(receipt) <= DERIVED_KEYS
    assert receipt["inputs"]["audit"] == {
        "path": str(audit_path.resolve()),
        "sha256": hashlib.sha256(audit_path.read_bytes()).hexdigest(),
    }
    assert receipt["inputs"]["canonical_html"]["sha256"] == GATE.EXPECTED_HTML_SHA
    assert receipt["canonical_html_sha256"] == GATE.EXPECTED_HTML_SHA
    assert receipt["acceptance_tier"] == "tier1"
    assert receipt["status"] not in {"passed", "approved"}
    serialized = json.dumps(receipt).lower()
    for forbidden in ("tier2", "human", "signoff", "sign_off", "approved_by", "aliased_route_note"):
        assert forbidden not in serialized


def test_cli_entrypoint_exit_codes(tmp_path: Path) -> None:
    audit_path = tmp_path / "staging-business-visual-audit.json"
    audit_path.write_text(json.dumps(recorded_defect_audit(tmp_path)), encoding="utf-8")
    output = tmp_path / "tier1-visual-approval-receipt.json"
    result = subprocess.run(
        [sys.executable, str(BUILDER_PATH), "--audit", str(audit_path), "--output", str(output)],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )

    assert result.returncode == 1, result.stderr
    assert "automated_rejected" in result.stdout
    assert json.loads(output.read_text(encoding="utf-8"))["status"] == "automated_rejected"
