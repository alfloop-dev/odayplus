"""Offline regression handback to ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001.

Reconnect at the existing run_journeys -> verify_receipt -> evaluate_gate path.
Reuse the COVERAGE suite's in-process HTTP/UI doubles, never #1891's runtime
receipts or a deployed target. Passing these tests is NOT live/SIMULATED proof.
The gate's journey statuses report receipt claims; its checks and overall
verdict must still reject missing evidence even when those claims say PASSED.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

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


def test_simulated_runs_per_journey_local_diagnostics_with_zero_network_calls() -> None:
    from copy import deepcopy

    common_checks = {
        "preflight:simulated_isolation",
        "preflight:simulated_tenant",
        "preflight:business_invitation",
        "preflight:business_store_scope",
    }

    control_scope = fixtures.scope_document()
    control_scope["evidence_class"] = "SIMULATED"
    control_ui = fixtures.OfflineUi()
    control_receipt, control_web, control_api = fixtures.run(
        scope=control_scope,
        evidence_class="SIMULATED",
        ui=control_ui,
    )

    broken_scope = deepcopy(control_scope)
    broken_scope["journeys"].pop("growth")
    broken_scope["journeys"]["governance"].pop("approval_ref")
    broken_scope["journeys"]["intake"]["writes"].pop("policy_probe")
    broken_scope["journeys"]["expansion"]["actors"].pop("approver")
    broken_scope["journeys"]["franchise"]["foreign_records"]["store_id"] = (
        broken_scope["journeys"]["franchise"]["records"]["store_id"]
    )
    broken_env = fixtures.credential_env()
    exp_approver_prefix = fixtures.bj.JOURNEYS_BY_ID["expansion"].env_prefix("approver")
    broken_env.pop(f"{exp_approver_prefix}_USERNAME")

    broken_ui = fixtures.OfflineUi()
    broken_receipt, broken_web, broken_api = fixtures.run(
        scope=broken_scope,
        environ=broken_env,
        evidence_class="SIMULATED",
        ui=broken_ui,
    )

    assert control_receipt["command"]["exit_code"] == 1
    assert broken_receipt["command"]["exit_code"] == 1
    assert control_web.calls == control_api.calls == control_ui.calls == []
    assert broken_web.calls == broken_api.calls == broken_ui.calls == []
    assert broken_receipt["receipt_digest"] != control_receipt["receipt_digest"]
    assert broken_receipt["summary"]["full_acceptance_eligible"] is False

    for row in broken_receipt["journeys"].values():
        assert row["status"] == "BLOCKED"
        assert row["first_failure"]["check"] == "preflight:simulated_isolation"
        assert row["requests"]["business_writes"] == 0
        assert row["requests"]["worker_or_provider_triggers"] == 0
        assert common_checks <= {b["check"] for b in row["blockers"]}

    assert {b["check"] for b in broken_receipt["journeys"]["operations"]["blockers"]} == common_checks
    assert "preflight:scope-authorization" in {
        b["check"] for b in broken_receipt["journeys"]["growth"]["blockers"]
    }
    assert "preflight:named-approval" in {
        b["check"] for b in broken_receipt["journeys"]["governance"]["blockers"]
    }
    assert "preflight:source" in {
        b["check"] for b in broken_receipt["journeys"]["intake"]["blockers"]
    }
    exp_blockers = {b["check"] for b in broken_receipt["journeys"]["expansion"]["blockers"]}
    assert {"preflight:named-approval", "preflight:approver_credential"} <= exp_blockers
    assert "preflight:scope-authorization" in {
        b["check"] for b in broken_receipt["journeys"]["franchise"]["blockers"]
    }
    assert fixtures.gate_report(broken_receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_simulated_cli_output_is_isolated_and_preserves_existing_live_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live_args = fixtures.bj.parse_args([])
    explicit_live_args = fixtures.bj.parse_args(["--evidence-class", "LIVE"])
    sim_args = fixtures.bj.parse_args(["--evidence-class", "SIMULATED"])
    assert live_args.output == fixtures.bj.DEFAULT_OUTPUT
    assert explicit_live_args.output == fixtures.bj.DEFAULT_OUTPUT
    assert sim_args.output == fixtures.bj.DEFAULT_SIMULATED_OUTPUT
    assert sim_args.output != live_args.output

    live_receipt, _, _ = fixtures.run()
    live_path = tmp_path / "business-journeys-receipt.json"
    live_bytes = (json.dumps(live_receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    live_path.write_bytes(live_bytes)

    monkeypatch.setattr(fixtures.bj, "DEFAULT_OUTPUT", live_path)
    monkeypatch.setattr(fixtures.bj, "DEFAULT_SIMULATED_OUTPUT", tmp_path / "business-journeys-simulated-receipt.json")

    assert fixtures.bj.main(["--evidence-class", "SIMULATED"]) == 1
    assert live_path.read_bytes() == live_bytes
    isolated_sim_path = tmp_path / "business-journeys-simulated-receipt.json"
    assert isolated_sim_path.is_file()
    isolated_sim = json.loads(isolated_sim_path.read_text(encoding="utf-8"))
    assert isolated_sim["evidence_class"] == "SIMULATED"
    assert isolated_sim["summary"]["status"] == "BLOCKED"

    # Targeting the LIVE default path explicitly must be refused without overwriting it.
    assert fixtures.bj.main(["--evidence-class", "SIMULATED", "--output", str(live_path)]) == 1
    assert live_path.read_bytes() == live_bytes

    # Targeting any existing LIVE receipt file at a custom path must also refuse overwrite.
    custom_live = tmp_path / "custom-live-receipt.json"
    custom_live.write_bytes(live_bytes)
    assert fixtures.bj.main(["--evidence-class", "SIMULATED", "--output", str(custom_live)]) == 1
    assert custom_live.read_bytes() == live_bytes

    # Writing to a dedicated SIMULATED output path succeeds and can overwrite an existing SIMULATED receipt.
    custom_sim = tmp_path / "sim-only.json"
    assert fixtures.bj.main(["--evidence-class", "SIMULATED", "--output", str(custom_sim)]) == 1
    assert fixtures.bj.main(["--evidence-class", "SIMULATED", "--output", str(custom_sim)]) == 1
    assert json.loads(custom_sim.read_text(encoding="utf-8"))["evidence_class"] == "SIMULATED"
    assert live_path.read_bytes() == live_bytes


@pytest.mark.parametrize(
    "journey_id,expected_check",
    [("franchise", "audit:report"), ("expansion", "audit:solve")],
)
def test_write_response_only_audit_cannot_pass_runner_or_full_gate(
    journey_id: str, expected_check: str
) -> None:
    web = fixtures.BusinessWeb()
    web.write_response_audit_only.add(journey_id)
    receipt, _, _ = fixtures.run(web)

    row = receipt["journeys"][journey_id]
    assert row["status"] == "FAILED"
    journey_blockers = fixtures.blockers(receipt, journey_id)
    assert row["first_failure"]["check"] == expected_check
    assert expected_check in journey_blockers
    assert set(journey_blockers.values()) == {"audit"}
    if journey_id == "franchise":
        assert journey_blockers == {expected_check: "audit"}
        # security.authorization allow event is present, but business audit events == 0
        report_corr = row["correlation_ids"]["report"]
        events_for_report = [e for e in web.audit if e.get("correlation_id") == report_corr]
        assert any(e.get("event_type") == "security.authorization" for e in events_for_report)
        assert not any(e.get("event_type") != "security.authorization" for e in events_for_report)
        assert row["audit_refs"] == []

    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "tamper_kind",
    ["actor", "action", "resource", "reason", "correlation_id"],
)
def test_platform_audit_field_mismatch_fails_runner_and_gate(tamper_kind: str) -> None:
    class TamperedAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/franchisee/reports") and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "operator.shell.franchisee.report":
                        if tamper_kind == "reason":
                            event["metadata"]["reason"] = "tampered reason"
                        else:
                            event[tamper_kind] = "tampered"
                        break
            return resp

    receipt, _, _ = fixtures.run(TamperedAuditWeb(), selection=["franchise"])
    assert receipt["journeys"]["franchise"]["status"] == "FAILED"
    assert fixtures.blockers(receipt, "franchise") == {"audit:report": "audit"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize("tamper_kind", ["actorName", "reason"])
def test_intake_domain_audit_field_mismatch_fails_runner_and_gate(tamper_kind: str) -> None:
    class TamperedIntakeAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/decide") and "/intake/" in path and resp.status < 400:
                audit_row = self.intake["auditEvents"][-1]
                if tamper_kind == "actorName":
                    audit_row["actorName"] = "wrong-actor"
                else:
                    audit_row["metadata"]["reason"] = "tampered reason"
            return resp

    receipt, _, _ = fixtures.run(TamperedIntakeAuditWeb(), selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert set(fixtures.blockers(receipt, "intake").values()) == {"audit"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize("journey_id", fixtures.bj.JOURNEY_IDS)
@pytest.mark.parametrize(
    "tamper_field",
    ["source", "actor", "action", "entity", "reason", "correlation_id"],
)
def test_resealed_audit_ref_source_and_fields_are_enforced_at_gate(
    journey_id: str, tamper_field: str
) -> None:
    receipt, _, _ = fixtures.run()
    ref = receipt["journeys"][journey_id]["audit_refs"][0]
    if tamper_field == "source":
        ref["source"] = "write-response"
    elif tamper_field == "reason":
        ref["reason"] = ""
    else:
        ref[tamper_field] = "tampered-value"
    fixtures.reseal(receipt)
    assert f"business_journey:{journey_id}" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_submit_nonempty_reason_mismatch_fails_runner_and_gate() -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["expansion"]["writes"]["submit"]["body"] = {"reason": "Scoped submission"}

    class UnrelatedReasonWeb(fixtures.BusinessWeb):
        def event(self, *args: Any, **kwargs: Any) -> str:
            if len(args) >= 2 and args[1] == "netplan.submitted":
                kwargs = {**kwargs, "reason": "Unrelated reason"}
            return super().event(*args, **kwargs)

    receipt, _, _ = fixtures.run(UnrelatedReasonWeb(), scope=scope, selection=["expansion"])
    entry = receipt["journeys"]["expansion"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "expansion") == {"audit:submit": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("tamper_mode", ["drop_digest", "forge_digest", "reuse_authz_id"])
def test_resealed_franchise_audit_reason_or_event_id_forgery_is_blocked(tamper_mode: str) -> None:
    receipt, _, _ = fixtures.run()
    franchise = receipt["journeys"]["franchise"]
    ref = franchise["audit_refs"][0]
    if tamper_mode == "drop_digest":
        ref["reason"] = "Unrelated non-empty reason"
        franchise["scope"]["authorized_outcomes"].pop("report_reason_digest")
    elif tamper_mode == "forge_digest":
        ref["reason"] = "Unrelated non-empty reason"
        franchise["scope"]["authorized_outcomes"]["report_reason_digest"] = (
            fixtures.bj.outcome_content_digest({"reason": "Unrelated non-empty reason"})
        )
    else:
        ref["event_id"] = ref["authorization_event_id"]

    fixtures.reseal(receipt)
    assert "business_journey:franchise" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_intake_policy_write_response_only_audit_fails_runner_and_gate() -> None:
    web = fixtures.BusinessWeb()
    web.write_response_audit_only.add("intake_policy")
    receipt, _, _ = fixtures.run(web, selection=["intake"])

    entry = receipt["journeys"]["intake"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "intake") == {"audit:policy_blocked_submission": "audit"}
    assert [ref["write"] for ref in entry["audit_refs"]] == ["decide"]
    sub_id = entry["policy_outcome"]["submission"]["audit_event_id"]
    assert not any(e.get("event_id") == sub_id for e in web.audit)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_intake_policy_audit_reason_mismatch_fails_runner_and_gate() -> None:
    class TamperedPolicyAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/canonical-intakes") and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "intake.submitted":
                        event["metadata"]["reason"] = "tampered policy reason"
                        break
            return resp

    receipt, _, _ = fixtures.run(TamperedPolicyAuditWeb(), selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert fixtures.blockers(receipt, "intake") == {"audit:policy_blocked_submission": "audit"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_resealed_intake_policy_audit_event_id_mismatch_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["intake"]["policy_outcome"]["submission"]["audit_event_id"] = str(uuid4())
    fixtures.reseal(receipt)
    assert "business_journey:intake" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "argv",
    [
        ["--evidence-class", "SIMULATED", "--evidence-class", "LIVE"],
        ["--evidence-class=SIMULATED", "--evidence-class=LIVE"],
        ["--evidence-class", "LIVE", "--evidence-class", "SIMULATED"],
        ["--evidence-class=LIVE", "--evidence-class=LIVE"],
    ],
)
def test_ambiguous_cli_evidence_class_refuses_without_touching_live_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    live_receipt, _, _ = fixtures.run()
    live_path = tmp_path / "business-journeys-receipt.json"
    live_bytes = (json.dumps(live_receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    live_path.write_bytes(live_bytes)
    custom_live = tmp_path / "custom-live.json"
    custom_live.write_bytes(live_bytes)

    monkeypatch.setattr(fixtures.bj, "DEFAULT_OUTPUT", live_path)
    monkeypatch.setattr(
        fixtures.bj,
        "DEFAULT_SIMULATED_OUTPUT",
        tmp_path / "business-journeys-simulated-receipt.json",
    )

    assert fixtures.bj.main(argv) == 1
    assert live_path.read_bytes() == live_bytes
    assert not (tmp_path / "business-journeys-simulated-receipt.json").exists()

    assert fixtures.bj.main([*argv, "--output", str(custom_live)]) == 1
    assert custom_live.read_bytes() == live_bytes


@pytest.mark.parametrize("bad_value", [[], {}])
def test_unhashable_json_values_never_raise_typeerror_in_runner_or_gate(bad_value: Any) -> None:
    scope = fixtures.scope_document()
    scope["evidence_class"] = "SIMULATED"
    scope["journeys"]["intake"]["writes"]["decide"]["action"] = bad_value
    receipt, web, api = fixtures.run(scope=scope, evidence_class="SIMULATED")
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert web.calls == api.calls == []
    assert any(
        "writes.decide.action" in b["detail"]
        for b in receipt["journeys"]["intake"]["blockers"]
    )

    good, _, _ = fixtures.run()
    good["journeys"]["franchise"]["audit_refs"][0]["source"] = bad_value
    fixtures.reseal(good)
    assert "business_journey:franchise" in fixtures.failing_checks(good)
    report = fixtures.gate_report(good)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False

    good_policy, _, _ = fixtures.run()
    good_policy["journeys"]["intake"]["policy_outcome"]["policy"] = bad_value
    fixtures.reseal(good_policy)
    assert "business_journey:intake" in fixtures.failing_checks(good_policy)
    assert fixtures.gate_report(good_policy)["full_acceptance"]["status"] == "BLOCKED"


def test_final_readback_get_foreign_tenant_fails_runner_and_gate() -> None:
    class ForeignReadbackIssueWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/operator/store-ops/issues/SO-ISS-1001"
                and resp.status == 200
                and resp.payload.get("issue", {}).get("status") == "triaged"
            ):
                resp.payload["issue"]["tenantId"] = fixtures.FOREIGN_TENANT
            return resp

    receipt, _, _ = fixtures.run(ForeignReadbackIssueWeb(), selection=["operations"])
    entry = receipt["journeys"]["operations"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "operations") == {
        "readback:readback_issue:tenant_binding": "tenant-isolation"
    }
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_final_readback_get_foreign_store_scope_fails_runner_and_gate() -> None:
    class ForeignReadbackStoreWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path.startswith("/api/v1/operator/shell/franchisee?storeId=ST-0412")
                and resp.status == 200
                and resp.payload.get("reports")
            ):
                resp.payload["meta"]["scope"]["storeId"] = "ST-0999"
            return resp

    receipt, _, _ = fixtures.run(ForeignReadbackStoreWeb(), selection=["franchise"])
    entry = receipt["journeys"]["franchise"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "franchise") == {
        "readback:readback_own_store:scope_binding": "tenant-isolation"
    }
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "tamper_case",
    [
        "scope_foreign_tenant",
        "foreign_record_matches_own",
        "denied_account_matches_primary",
        "actor_account_mismatch",
        "denied_holds_write_role",
        "denied_holds_grant",
    ],
)
def test_resealed_contradictory_scope_actor_or_foreign_identity_is_blocked(
    tamper_case: str,
) -> None:
    receipt, _, _ = fixtures.run()
    franchise = receipt["journeys"]["franchise"]
    if tamper_case == "scope_foreign_tenant":
        franchise["scope"]["tenant_id"] = fixtures.FOREIGN_TENANT
    elif tamper_case == "foreign_record_matches_own":
        franchise["scope"]["foreign_records"]["store_id"] = "ST-0412"
    elif tamper_case == "denied_account_matches_primary":
        franchise["scope"]["account_ids"]["denied"] = franchise["scope"]["account_ids"]["primary"]
    elif tamper_case == "actor_account_mismatch":
        franchise["actor"]["account_ids"]["primary"] = fixtures.FOREIGN_TENANT
    elif tamper_case == "denied_holds_write_role":
        franchise["actor"]["verified_business_roles"]["denied"] = [
            "operations_manager",
            "franchisee",
        ]
    else:
        franchise["actor"]["verified_grants"]["denied"] = dict(
            franchise["actor"]["verified_grants"]["primary"]
        )

    fixtures.reseal(receipt)
    assert "business_journey:franchise" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_audit_events_non_200_response_with_events_body_fails_runner_and_gate() -> None:
    class Audit503Web(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "GET" and path.startswith("/api/v1/audit/events") and resp.status == 200:
                if any(
                    e.get("event_type") == "intake.submitted"
                    for e in resp.payload.get("events", [])
                ):
                    return fixtures.Resp(503, resp.payload)
            return resp

    receipt, _, _ = fixtures.run(Audit503Web(), selection=["intake"])
    entry = receipt["journeys"]["intake"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "intake") == {"audit:policy_blocked_submission": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("bad_outcome", ["rejected", "", None])
def test_intake_policy_non_accepted_business_audit_outcome_fails_runner_and_gate(
    bad_outcome: str | None,
) -> None:
    class RejectedAuditOutcomeWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/canonical-intakes" and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "intake.submitted":
                        event["outcome"] = bad_outcome
                        break
            return resp

    receipt, _, _ = fixtures.run(RejectedAuditOutcomeWeb(), selection=["intake"])
    entry = receipt["journeys"]["intake"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "intake") == {"audit:policy_blocked_submission": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("bad_outcome", ["idempotent_replay", "rejected"])
def test_adlift_non_accepted_business_audit_outcome_fails_runner_and_gate(
    bad_outcome: str,
) -> None:
    class ReplayAdliftAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "adlift.incrementality_evaluated.v1":
                        event["outcome"] = bad_outcome
                        break
            return resp

    receipt, _, _ = fixtures.run(ReplayAdliftAuditWeb(), selection=["growth"])
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "growth") == {"audit:adlift_job": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_platform_audit_ref_rejected_outcome_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["franchise"]["audit_refs"][0]["outcome"] = "rejected"
    fixtures.reseal(receipt)
    assert "business_journey:franchise" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_adlift_response_audit_event_id_mismatch_fails_runner_and_gate() -> None:
    class MismatchedAdliftAuditIdWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status < 400:
                resp.payload["audit_event_id"] = "evt-9999"
            return resp

    receipt, _, _ = fixtures.run(MismatchedAdliftAuditIdWeb(), selection=["growth"])
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "growth") == {"audit:adlift_job": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("tamper_kind", ["job_id", "result_id", "drop_captured_audit_id"])
def test_resealed_growth_job_ref_and_adlift_audit_id_binding_is_enforced(
    tamper_kind: str,
) -> None:
    receipt, _, _ = fixtures.run()
    growth = receipt["journeys"]["growth"]
    if tamper_kind == "job_id":
        growth["job_refs"][0]["job_id"] = "ALJ-other"
    elif tamper_kind == "result_id":
        growth["job_refs"][0]["result_id"] = "ALR-other"
    else:
        growth["captured"].pop("adlift_audit_event_id")

    fixtures.reseal(receipt)
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_priceops_submit_reason_matches_native_contract_not_comment() -> None:
    from apps.api.app.routes.priceops import PriceOpsSubmitPayload

    assert "reason" in PriceOpsSubmitPayload.model_fields
    assert "comment" not in PriceOpsSubmitPayload.model_fields

    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["price_action"] = {
        "action": "submit",
        "body": {"comment": "ignored comment"},
    }
    receipt, _, _ = fixtures.run(scope=scope, selection=["growth"])
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "PASSED"
    assert growth["scope"]["authorized_outcomes"]["price_action_reason"] == "submitted for pilot approval"

    class CommentReasonAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and "/priceops/plans/" in path and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "priceops.submitted.v1":
                        event["metadata"]["reason"] = "ignored comment"
                        break
            return resp

    bad_receipt, _, _ = fixtures.run(CommentReasonAuditWeb(), scope=scope, selection=["growth"])
    assert bad_receipt["journeys"]["growth"]["status"] == "FAILED"
    assert fixtures.blockers(bad_receipt, "growth") == {"audit:price_action": "audit"}
    assert fixtures.gate_report(bad_receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize("target", ["policy_correlation", "write_correlation"])
def test_unhashable_correlation_id_in_resealed_receipt_is_blocked_without_typeerror(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run()
    if target == "policy_correlation":
        intake = receipt["journeys"]["intake"]
        intake["policy_outcome"]["correlation_id"] = ["x"]
        intake["correlation_ids"]["policy_blocked_submission"] = ["x"]
        expected_check = "business_journey:intake"
    else:
        receipt["journeys"]["operations"]["correlation_ids"]["transition"] = ["x"]
        expected_check = "business_journey:operations"

    fixtures.reseal(receipt)
    assert expected_check in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
