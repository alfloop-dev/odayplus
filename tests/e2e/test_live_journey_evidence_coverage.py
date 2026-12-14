"""Offline regression handback to ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001.

Reconnect at the existing run_journeys -> verify_receipt -> evaluate_gate path.
Reuse the COVERAGE suite's in-process HTTP/UI doubles, never #1891's runtime
receipts or a deployed target. Passing these tests is NOT live/SIMULATED proof.
The gate's journey statuses report receipt claims; its checks and overall
verdict must still reject missing evidence even when those claims say PASSED.
"""

from __future__ import annotations

import json

import pytest

from tests.e2e import test_live_business_journeys as fixtures


@pytest.mark.parametrize("asserted_proof", [None, "isolation", "tenant", "invitation", "store_scope", "all"])
def test_relabelled_full_scope_cannot_arm_simulated_execution(asserted_proof: str | None) -> None:
    scope = fixtures.scope_document()
    scope["evidence_class"] = "SIMULATED"
    # Uploaded flags/records are not authenticated observations, even when all
    # four missing trust boundaries are claimed by the caller.
    for key in ("isolation", "tenant", "invitation", "store_scope"):
        if asserted_proof in (key, "all"):
            scope[key] = {"verified": True, "approved": True, "evidence_ref": "caller-claim"}
    receipt, web, api = fixtures.run(scope=scope, evidence_class="SIMULATED")
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert receipt["command"]["argv"][1:3] == ["--evidence-class", "SIMULATED"]
    assert receipt["command"]["exit_code"] == 1
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert web.calls == api.calls == []
    for row in receipt["journeys"].values():
        assert row["first_failure"]["check"] == "preflight:simulated_isolation"
        assert row["preflight_passed"] is False
        assert row["requests"]["business_writes"] == row["requests"]["worker_or_provider_triggers"] == 0
        assert row["ui_checks"] == row["audit_refs"] == []
        assert {b["check"] for b in row["blockers"]} == {
            "preflight:simulated_isolation", "preflight:simulated_tenant",
            "preflight:business_invitation", "preflight:business_store_scope",
        }
        assert "pure administrators only" in row["blockers"][2]["detail"]
    report = fixtures.gate_report(receipt)
    assert report["ok"] is True  # Offline platform fixture, not business proof.
    assert report["full_acceptance"]["evidence_class"] == "SIMULATED"
    assert report["full_acceptance"]["journeys"] == {j: "BLOCKED" for j in fixtures.bj.JOURNEY_IDS}
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("option", [
    ["--evidence-class", "SIMULATED"],
    ["--evidence-class=SIMULATED"],
    ["--evidence-class", "LIVE", "--evidence-class=SIMULATED"],
    ["--evidence-class=SIMULATED", "--evidence-class", "LIVE"],
    ["--evidence-class", "LIVE", "--evidence-class=LIVE"],
    ["--evidence-class"],
    ["--evidence-class="],
    ["--evidence-class", "unknown"],
])
def test_argv_conflicts_cannot_upgrade_resealed_success_through_evaluate_gate(option: list[str]) -> None:
    # Keep complete successful per-write/readback/audit fixtures, falsely claim
    # LIVE in both metadata fields, then reseal. The argv boundary alone fails.
    receipt, _, _ = fixtures.run()
    receipt["command"]["argv"] = [fixtures.bj.RUNNER_PATH, *option]
    fixtures.reseal(receipt)
    assert receipt["evidence_class"] == receipt["scope_authorization"]["evidence_class"] == "LIVE"
    assert receipt["summary"]["full_acceptance_eligible"] is True
    assert fixtures.failing_checks(receipt) == {"business_journeys:evidence_class"}
    report = fixtures.gate_report(receipt)
    assert report["ok"] is True
    assert {b["check"] for b in report["full_acceptance"]["blockers"]} == {"business_journeys:evidence_class"}
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("option", [[], ["--evidence-class", "LIVE"], ["--evidence-class=LIVE"]])
def test_unambiguous_live_command_still_passes_full_gate(option: list[str]) -> None:
    receipt, _, _ = fixtures.run(command=[fixtures.bj.RUNNER_PATH, *option])
    assert fixtures.failing_checks(receipt) == set()
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "PASSED"


@pytest.mark.parametrize("evidence_class,option", [
    ("LIVE", ["--evidence-class=SIMULATED"]),
    ("SIMULATED", []),
    ("SIMULATED", ["--evidence-class=LIVE"]),
    ("LIVE", ["--evidence-class=SIMULATED", "--evidence-class=LIVE"]),
])
def test_producer_class_argv_mismatch_refuses_before_network(evidence_class: str, option: list[str]) -> None:
    scope = fixtures.scope_document()
    scope["evidence_class"] = evidence_class
    receipt, web, api = fixtures.run(
        scope=scope, evidence_class=evidence_class,
        command=[fixtures.bj.RUNNER_PATH, *option],
    )
    assert receipt["summary"]["status"] == "BLOCKED"
    assert web.calls == api.calls == []
    assert all(row["first_failure"]["check"] == "evidence:command_class"
               for row in receipt["journeys"].values())


@pytest.mark.parametrize("option", [["--evidence-class", "SIMULATED"], ["--evidence-class=SIMULATED"]])
def test_explicit_simulated_scope_and_argv_cannot_be_relabelled_live(option: list[str]) -> None:
    receipt, _, _ = fixtures.run()
    receipt["command"]["argv"] = [fixtures.bj.RUNNER_PATH, *option]
    receipt["evidence_class"] = receipt["scope_authorization"]["evidence_class"] = "SIMULATED"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:evidence_class"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"
    receipt["evidence_class"] = receipt["scope_authorization"]["evidence_class"] = "LIVE"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:evidence_class"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_old_receipt_schema_cannot_claim_the_new_evidence_contract() -> None:
    receipt, _, _ = fixtures.run()
    assert receipt["schema_version"] == 3
    receipt["schema_version"] = 2
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:schema"}


@pytest.mark.parametrize("missing", ["evidence_class", "scope_class"])
def test_missing_evidence_class_fails_closed_after_resealing(missing: str) -> None:
    receipt, _, _ = fixtures.run()
    if missing == "scope_class":
        receipt["scope_authorization"].pop("evidence_class")
    else:
        receipt.pop("evidence_class")
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:evidence_class"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_simulated_does_not_admit_dev_admin_or_bypass_any_request_guard() -> None:
    manifest = fixtures.manifest("dev-admin")
    scope = fixtures.scope_document()
    scope["evidence_class"] = "SIMULATED"
    receipt, web, api = fixtures.run(
        manifest_doc=manifest, expected_digest=manifest["manifest_digest"],
        scope=scope, evidence_class="SIMULATED", caller_profile="full",
    )
    assert receipt["evidence_class"] == "SIMULATED"
    assert receipt["summary"]["status"] == "NOT_ADMITTED"
    assert receipt["command"]["exit_code"] == 1
    assert web.calls == api.calls == []
    assert all(row["first_failure"]["check"] == "preflight:release_profile_admission"
               for row in receipt["journeys"].values())
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_historical_two_passed_shape_cannot_replace_six_journey_proof() -> None:
    # Deliberately NOT the historical receipt: its original bytes stay untouched.
    receipt, _, _ = fixtures.run()
    receipt["evidence_class"] = "SIMULATED"
    for journey_id, row in receipt["journeys"].items():
        row.pop("status")
        row.pop("audit_refs")
        if journey_id in {"operations", "franchise"}:
            row["passed"] = True
    fixtures.reseal(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["journeys"] == {
        journey_id: "BLOCKED" for journey_id in fixtures.bj.JOURNEY_IDS
    }
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert {f"business_journey:{j}" for j in fixtures.bj.JOURNEY_IDS} <= {
        b["check"] for b in report["full_acceptance"]["blockers"]
    }
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("journey_id", fixtures.bj.JOURNEY_IDS)
@pytest.mark.parametrize("missing", ["journey", "audit_refs"])
def test_each_missing_evidence_reaches_the_full_acceptance_gate(
    journey_id: str, missing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    receipt, _, _ = fixtures.run()
    if missing == "journey":
        receipt["journeys"].pop(journey_id)
    else:
        receipt["journeys"][journey_id].pop("audit_refs")
    # Leave the optimistic producer summary/exit intact and recompute the seal:
    # rejection must come from the existing per-journey evidence boundary.
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}

    report = fixtures.gate_report(receipt)
    full = report["full_acceptance"]
    assert report["ok"] is True  # Platform health cannot replace business proof.
    assert full["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    expected_claims = {key: "PASSED" for key in fixtures.bj.JOURNEY_IDS}
    if missing == "journey":
        expected_claims[journey_id] = "BLOCKED"
    assert full["journeys"] == expected_claims
    checks = {
        check["name"]: check
        for check in full["checks"]
        if check["name"].startswith("business_journey:")
    }
    assert {name: check["ok"] for name, check in checks.items()} == {
        f"business_journey:{key}": key != journey_id for key in fixtures.bj.JOURNEY_IDS
    }
    (blocker,) = full["blockers"]
    assert blocker["check"] == f"business_journey:{journey_id}"
    assert (
        "journey receipt missing" if missing == "journey" else "audit refs missing"
    ) in blocker["detail"]
    assert blocker["dependency"] == "business-journey"
    assert blocker["next_action"]
    assert fixtures.fixtures.gate._report_full_acceptance(report, require=True) == 1
    assert "Full product acceptance: BLOCKED" in capsys.readouterr().out


@pytest.mark.parametrize("failed_audit", [False, True], ids=["blocked", "failed-and-blocked"])
def test_mixed_journey_statuses_keep_precise_blockers_and_overall_verdict(
    failed_audit: bool,
) -> None:
    env = fixtures.credential_env()
    prefix = fixtures.bj.JOURNEYS_BY_ID["operations"].env_prefix("primary")
    env.pop(f"{prefix}_PASSWORD")
    web = fixtures.BusinessWeb()
    if failed_audit:
        web.drop_audit.add("franchise")

    receipt, _, _ = fixtures.run(web, environ=env)
    expected = {key: "PASSED" for key in fixtures.bj.JOURNEY_IDS}
    expected["operations"] = "BLOCKED"
    if failed_audit:
        expected["franchise"] = "FAILED"
    assert {key: row["status"] for key, row in receipt["journeys"].items()} == expected
    assert receipt["summary"]["statuses"] == expected
    assert receipt["summary"]["status"] == ("FAILED" if failed_audit else "BLOCKED")
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert receipt["complete_selection"] is True
    assert receipt["command"]["exit_code"] == 1
    assert fixtures.blockers(receipt, "operations") == {
        "preflight:primary_credential": "business-credential"
    }
    requests = receipt["journeys"]["operations"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0
    if failed_audit:
        assert fixtures.blockers(receipt, "franchise") == {"audit:report": "audit"}

    report = fixtures.gate_report(receipt)
    full = report["full_acceptance"]
    assert report["ok"] is True
    assert full["journeys"] == expected
    assert full["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    assert {
        check["name"]: check["ok"]
        for check in full["checks"]
        if check["name"].startswith("business_journey:")
    } == {
        f"business_journey:{key}": status == "PASSED" for key, status in expected.items()
    }
    assert {blocker["check"] for blocker in full["blockers"]} == {
        "business_journeys:command_exit",
        "business_journeys:complete_selection",
        *(f"business_journey:{key}" for key, status in expected.items() if status != "PASSED"),
    }


@pytest.mark.parametrize(
    "case",
    ["audit_report", "simulated_isolation", "empty_object", "missing_key"],
)
def test_passed_journey_with_first_failure_is_rejected_by_evaluate_gate(case: str) -> None:
    receipt, _, _ = fixtures.run()
    if case == "audit_report":
        web = fixtures.BusinessWeb()
        web.drop_audit.add("franchise")
        bad, _, _ = fixtures.run(web)
        failure = bad["journeys"]["franchise"]["first_failure"]
        assert failure["check"] == "audit:report"
        receipt["journeys"]["franchise"]["first_failure"] = failure
    elif case == "simulated_isolation":
        sim_scope = fixtures.scope_document()
        sim_scope["evidence_class"] = "SIMULATED"
        sim, _, _ = fixtures.run(scope=sim_scope, evidence_class="SIMULATED")
        failure = sim["journeys"]["franchise"]["first_failure"]
        assert failure["check"] == "preflight:simulated_isolation"
        receipt["journeys"]["franchise"]["first_failure"] = failure
    elif case == "empty_object":
        receipt["journeys"]["franchise"]["first_failure"] = {}
    else:
        receipt["journeys"]["franchise"].pop("first_failure")

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:franchise"}
    report = fixtures.gate_report(receipt)
    assert report["ok"] is True
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    assert {b["check"] for b in report["full_acceptance"]["blockers"]} == {
        "business_journey:franchise"
    }
    assert "first_failure" in report["full_acceptance"]["blockers"][0]["detail"]


@pytest.mark.parametrize(
    "bad_class,requested_class",
    [
        ({"label": "LIVE", "note": "raw-note", "password": "secret-val"}, "LIVE"),
        ({"label": "SIMULATED", "note": "raw-note"}, "SIMULATED"),
        (["LIVE"], "LIVE"),
        (123, "LIVE"),
        (True, "LIVE"),
        (None, "LIVE"),
        ("UNKNOWN", "LIVE"),
    ],
)
def test_invalid_scope_evidence_class_is_rejected_and_clamped_to_null(
    bad_class: object, requested_class: str
) -> None:
    scope = fixtures.scope_document()
    scope["evidence_class"] = bad_class
    receipt, web, api = fixtures.run(scope=scope, evidence_class=requested_class)

    assert web.calls == api.calls == []
    assert receipt["summary"]["status"] == "BLOCKED"
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert receipt["command"]["exit_code"] == 1
    assert receipt["scope_authorization"]["evidence_class"] is None
    assert fixtures.bj._forbidden_keys(receipt) == []
    if isinstance(bad_class, dict):
        dumped = json.dumps(receipt)
        assert "raw-note" not in dumped
        assert "secret-val" not in dumped
        assert "label" not in dumped
    for row in receipt["journeys"].values():
        assert row["status"] == "BLOCKED"
        assert row["first_failure"]["check"] == "scope:authorization"
        assert "evidence_class" in row["first_failure"]["detail"]
        assert row["requests"]["business_writes"] == 0

    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    assert "business_journeys:evidence_class" in {
        b["check"] for b in report["full_acceptance"]["blockers"]
    }


def test_omitted_scope_evidence_class_keeps_live_default_and_blocks_simulated() -> None:
    scope = fixtures.scope_document()
    assert "evidence_class" not in scope

    live_receipt, _, _ = fixtures.run(scope=scope, evidence_class="LIVE")
    assert live_receipt["scope_authorization"]["evidence_class"] == "LIVE"
    assert live_receipt["summary"]["status"] == "PASSED"
    assert fixtures.failing_checks(live_receipt) == set()
    assert fixtures.gate_report(live_receipt)["full_acceptance"]["status"] == "PASSED"

    sim_receipt, web, api = fixtures.run(scope=scope, evidence_class="SIMULATED")
    assert web.calls == api.calls == []
    assert sim_receipt["scope_authorization"]["evidence_class"] == "LIVE"
    assert sim_receipt["summary"]["status"] == "BLOCKED"
    for row in sim_receipt["journeys"].values():
        assert row["first_failure"]["check"] == "scope:authorization"
        assert "differs" in row["first_failure"]["detail"]
        assert {
            "preflight:simulated_isolation",
            "preflight:simulated_tenant",
            "preflight:business_invitation",
            "preflight:business_store_scope",
        } <= {b["check"] for b in row["blockers"]}
