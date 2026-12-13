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
