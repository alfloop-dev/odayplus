"""Offline regression handback to ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001.

Reconnect at the existing run_journeys -> verify_receipt -> evaluate_gate path.
Reuse the COVERAGE suite's in-process HTTP/UI doubles, never #1891's runtime
receipts or a deployed target. Passing these tests is NOT live/SIMULATED proof.
The gate's journey statuses report receipt claims; its checks and overall
verdict must still reject missing evidence even when those claims say PASSED.
"""

from __future__ import annotations

import pytest

from tests.e2e import test_live_business_journeys as fixtures


def test_simulated_producer_success_cannot_be_upgraded_to_full_acceptance() -> None:
    scope = fixtures.scope_document()
    scope["evidence_class"] = "SIMULATED"
    receipt, _, _ = fixtures.run(scope=scope, evidence_class="SIMULATED")
    # These are still offline doubles, not a new SIMULATED integration run.
    assert set(receipt["summary"]["statuses"].values()) == {"PASSED"}
    assert receipt["command"]["exit_code"] == 0
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert all(row["first_failure"] is None for row in receipt["journeys"].values())
    # Even an optimistic re-sealed producer claim cannot change evidence class.
    receipt["summary"]["full_acceptance_eligible"] = True
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:evidence_class"}
    report = fixtures.gate_report(receipt)
    assert report["ok"] is True
    assert report["full_acceptance"]["evidence_class"] == "SIMULATED"
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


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
