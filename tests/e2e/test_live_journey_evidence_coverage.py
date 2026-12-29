"""Offline regression handback to ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001.

Reconnect at the existing run_journeys -> verify_receipt -> evaluate_gate path.
Reuse the COVERAGE suite's in-process HTTP/UI doubles, never #1891's runtime
receipts or a deployed target. Passing these tests is NOT live/SIMULATED proof.
The gate's journey statuses report receipt claims; its checks and overall
verdict must still reject missing evidence even when those claims say PASSED.
"""

from __future__ import annotations

import json
from copy import deepcopy
from itertools import combinations
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from modules.netplan.application.production import NETPLAN_PRODUCTION_SOLVER_VERSION
from shared.auth import rbac
from shared.auth.identity import Role
from shared.identity.invitation_provenance import SIMULATED_BUSINESS_ROLES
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
        assert {b["check"] for b in row["blockers"]} == {"preflight:simulated_isolation"}
    assert fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["ok"] is True  # Offline platform fixture, not business proof.
    assert report["full_acceptance"]["evidence_class"] == "SIMULATED"
    assert report["full_acceptance"]["journeys"] == {j: "BLOCKED" for j in fixtures.bj.JOURNEY_IDS}
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["full_acceptance"]["status"] != "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_caller_claims_on_a_dev_admin_release_cannot_replace_identity_readback() -> None:
    """A right-looking scope, labels and environment still need the served identity rows."""
    scope, env, readback = fixtures.simulated_six_journey_inputs(fixtures.DEV_ADMIN_DIGEST)
    for key in ("isolation", "tenant", "invitation", "store_scope"):
        scope[key] = {"verified": True, "approved": True, "evidence_ref": "caller-claim"}
    env.update({"ODP_DEPLOY_ENV": "dev", "ODP_RELEASE_PROFILE": "dev-admin"})
    receipt, web, _ = fixtures.run_simulated(
        scope=scope, environ=env, caller_profile="dev-admin",
        identity_provenance=fixtures.replace(readback, users=[], audit_events=[]),
    )
    fixtures.assert_simulated_blocked_without_effects(receipt, web)
    assert all(
        "preflight:business_invitation" in fixtures.blockers(receipt, j)
        for j in fixtures.bj.JOURNEY_IDS
    )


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


def test_simulated_executes_on_dev_admin_without_admitting_live_or_full_acceptance() -> None:
    receipt, web, api = fixtures.run_simulated(caller_profile="full")
    assert receipt["evidence_class"] == "SIMULATED"
    assert receipt["release"]["caller_profile_override_refused"] is True
    assert receipt["release"]["full_profile_admitted"] is False
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert receipt["summary"]["statuses"] == {
        j: "PASSED" for j in fixtures.bj.JOURNEY_IDS
    }
    assert web.business_writes and api.calls

    # The very same release, account set and tenant stays NOT_ADMITTED for LIVE.
    scope, env, readback = fixtures.simulated_six_journey_inputs(fixtures.DEV_ADMIN_DIGEST)
    scope["evidence_class"] = "LIVE"
    live, live_web, live_api = fixtures.run_simulated(
        scope=scope, environ=env, identity_provenance=readback, evidence_class="LIVE",
    )
    assert live["summary"]["status"] == "NOT_ADMITTED"
    assert live["command"]["exit_code"] == 1
    assert live_web.calls == live_api.calls == []
    assert all(row["first_failure"]["check"] == "preflight:release_profile_admission"
               for row in live["journeys"].values())


@pytest.mark.parametrize("relabel_live", [False, True])
def test_six_passed_simulated_receipt_never_claims_full_acceptance(relabel_live: bool) -> None:
    receipt, _, _ = fixtures.run_simulated()
    assert receipt["evidence_class"] == "SIMULATED"
    assert receipt["command"]["exit_code"] == 0
    assert receipt["summary"] == {
        "status": "PASSED", "full_acceptance_eligible": False,
        "statuses": {j: "PASSED" for j in fixtures.bj.JOURNEY_IDS},
    }
    # Claim more than the runner can: eligible for acceptance, resealed.
    receipt["summary"]["full_acceptance_eligible"] = True
    if relabel_live:
        receipt["evidence_class"] = receipt["scope_authorization"]["evidence_class"] = "LIVE"
        receipt["command"]["argv"] = [fixtures.bj.RUNNER_PATH]
    fixtures.reseal(receipt)
    digest = fixtures.DEV_ADMIN_DIGEST
    failing = fixtures.failing_checks(receipt, expected_digest=digest)
    assert "business_journeys:sealed_profile" in failing
    assert ("business_journeys:evidence_class" in failing) is not relabel_live
    # Even relabelled LIVE, each journey still carries SIMULATED invitations.
    assert {f"business_journey:{j}" for j in fixtures.bj.JOURNEY_IDS} <= failing
    for profile, expected in (("full", "BLOCKED"), ("dev-admin", "NOT_ADMITTED")):
        report = fixtures.gate_report(
            receipt, expected_manifest_digest=digest, release_profile=profile)
        assert report["full_acceptance"]["status"] == expected
        assert report["release_profile"]["full_product_acceptance_claimed"] is False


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
    assert fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["journeys"] == {
        journey_id: "BLOCKED" for journey_id in fixtures.bj.JOURNEY_IDS
    }
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["full_acceptance"]["status"] != "PASSED"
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
        assert "preflight:simulated_isolation" in {b["check"] for b in row["blockers"]}


def test_simulated_scope_defects_block_their_own_journey_before_any_sign_in() -> None:
    scope, env, readback = fixtures.simulated_six_journey_inputs(fixtures.DEV_ADMIN_DIGEST)
    scope["journeys"].pop("growth")
    scope["journeys"]["governance"].pop("approval_ref")
    scope["journeys"]["intake"]["writes"].pop("policy_probe")
    scope["journeys"]["expansion"]["actors"].pop("approver")
    scope["journeys"]["franchise"]["foreign_records"]["store_id"] = (
        scope["journeys"]["franchise"]["records"]["store_id"]
    )
    env.pop(f"{fixtures.bj.JOURNEYS_BY_ID['expansion'].env_prefix('approver')}_USERNAME")
    receipt, web, _ = fixtures.run_simulated(
        scope=scope, environ=env, identity_provenance=readback)

    # Only the intact journey signs anyone in; one defect never stops another journey.
    assert receipt["summary"]["statuses"]["operations"] == "PASSED"
    broken = tuple(j for j in fixtures.bj.JOURNEY_IDS if j != "operations")
    fixtures.assert_simulated_blocked_without_effects(receipt, web, broken)
    for jid, checks in {
        "growth": {"preflight:scope-authorization"},
        "governance": {"preflight:named-approval"},
        "intake": {"preflight:source"},
        "expansion": {"preflight:named-approval", "preflight:approver_credential"},
        "franchise": {"preflight:scope-authorization"},
    }.items():
        assert checks <= set(fixtures.blockers(receipt, jid))
        assert receipt["journeys"][jid]["requests"]["auth_requests"] == 0
    assert receipt["summary"]["full_acceptance_eligible"] is False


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
    [
        "actor", "action", "resource", "correlation_id", "outcome", "event_type",
        "tenant_id", "storeId", "reportId", "category", "reasonDigest",
        "digest_missing", "digest_not_text", "text_instead_of_digest", "text_beside_digest",
    ],
)
def test_platform_audit_field_mismatch_fails_runner_and_gate(tamper_kind: str) -> None:
    text = fixtures.scope_document()["journeys"]["franchise"]["writes"]["report"]["body"]["message"]

    def tamper(event: dict[str, Any]) -> None:
        metadata = event["metadata"]
        if tamper_kind == "tenant_id":
            metadata["tenant_id"] = fixtures.FOREIGN_TENANT
        elif tamper_kind == "reasonDigest":
            metadata["reasonDigest"] = fixtures.bj.outcome_content_digest({"reason": "another text"})
        elif tamper_kind == "digest_not_text":
            metadata["reasonDigest"] = [metadata["reasonDigest"]]
        elif tamper_kind in {"storeId", "reportId", "category"}:
            metadata[tamper_kind] = "tampered"
        elif tamper_kind in {"digest_missing", "text_instead_of_digest"}:
            metadata.pop("reasonDigest")
        elif tamper_kind != "text_beside_digest":
            event[tamper_kind] = "tampered"
        if tamper_kind.startswith("text_"):
            metadata["reason"] = text

    class TamperedAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/franchisee/reports") and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "operator.shell.franchisee.report":
                        tamper(event)
                        break
            return resp

    receipt, _, _ = fixtures.run(TamperedAuditWeb(), selection=["franchise"])
    entry = receipt["journeys"]["franchise"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "franchise") == {"audit:report": "audit"}
    assert entry["audit_refs"] == []
    [check] = [row for row in entry["checks"] if row["name"] == "audit:report"]
    assert text not in check["detail"]
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize(
    "fault",
    [
        None, "row_missing", "row_duplicate", "rows_not_a_list", "store", "subject", "report",
        "category", "message", "correlation", "content_outcome", "reason_outcome",
    ],
)
def test_franchise_reason_digest_needs_the_one_authorized_own_store_report(
    fault: str | None,
) -> None:
    subject = fixtures.account_id("franchisee.owner")
    digest = fixtures.bj.outcome_content_digest
    row: dict[str, Any] = {
        "reportId": "FR-1", "storeId": "ST-0412", "subjectId": subject, "category": "equipment",
        "message": "Freezer temperature alarm", "correlationId": "corr-report",
    }
    metadata = {
        "reportId": "FR-1", "storeId": "ST-0412", "category": "equipment",
        "reasonDigest": digest({"reason": row["message"]}),
    }
    outcomes = {
        "report_content_digest": digest({"category": row["category"], "message": row["message"]}),
        "report_reason_digest": metadata["reasonDigest"],
    }
    rows: Any = [{**row, "reportId": "FR-0", "message": "Earlier report"}, row]
    changed = {
        "store": ("storeId", "ST-0999"), "subject": ("subjectId", fixtures.FOREIGN_TENANT),
        "report": ("reportId", "FR-2"), "category": ("category", "supply"),
        "message": ("message", "Changed afterwards"), "correlation": ("correlationId", "corr-other"),
    }
    if fault in changed:
        key, value = changed[fault]
        row[key] = value
    elif fault == "row_missing":
        rows.pop()
    elif fault == "row_duplicate":
        rows.append(dict(row))
    elif fault == "rows_not_a_list":
        rows = {"FR-1": row}
    elif fault is not None:
        outcomes[f"report_{fault}".replace("_outcome", "_digest")] = digest({"reason": "other"})
    served = fixtures.bj._franchise_report_reason_digest(
        metadata, rows, report_id="FR-1", store_id="ST-0412", subject_id=subject,
        correlation_id="corr-report", outcomes=outcomes,
    )
    assert served == ("" if fault else metadata["reasonDigest"])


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
        ref["reason_digest" if journey_id == "franchise" else "reason"] = ""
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


@pytest.mark.parametrize(
    "tamper_mode", ["drop_digest", "forge_digest", "forge_ref", "text_for_digest", "reuse_authz_id"]
)
def test_resealed_franchise_audit_reason_or_event_id_forgery_is_blocked(tamper_mode: str) -> None:
    receipt, _, _ = fixtures.run()
    franchise = receipt["journeys"]["franchise"]
    ref = franchise["audit_refs"][0]
    unrelated = fixtures.bj.outcome_content_digest({"reason": "Unrelated non-empty reason"})
    if tamper_mode == "drop_digest":
        franchise["scope"]["authorized_outcomes"].pop("report_reason_digest")
    elif tamper_mode == "forge_digest":
        ref["reason_digest"] = unrelated
        franchise["scope"]["authorized_outcomes"]["report_reason_digest"] = unrelated
    elif tamper_mode == "forge_ref":
        ref["reason_digest"] = unrelated
    elif tamper_mode == "text_for_digest":
        ref.pop("reason_digest")
        ref["reason"] = franchise["after"]["state"]["reports"][-1]["message"]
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
    scope, _, _ = fixtures.simulated_six_journey_inputs(fixtures.DEV_ADMIN_DIGEST)
    scope["journeys"]["intake"]["writes"]["decide"]["action"] = bad_value
    receipt, web, _ = fixtures.run_simulated(scope=scope, selection=["intake"])
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert web.calls == []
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


def test_growth_missing_status_and_history_on_final_get_fails_runner_and_gate() -> None:
    class MissingPlanStateOnFinalGetWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/priceops/plans/PLN-2001"
                and resp.status == 200
                and resp.payload.get("status") == "pending_approval"
            ):
                resp.payload.pop("status", None)
                resp.payload.pop("status_history", None)
            return resp

    receipt, web, _ = fixtures.run(MissingPlanStateOnFinalGetWeb(), selection=["growth"])
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "FAILED"
    assert entry["after"]["state"] == {
        "status": None,
        "status_history": None,
        "items": web.plan["items"],
        "created_by": web.plan["created_by"],
        "approvals": [],
        "simulation": None,
        "optimization": web.plan["optimization"],
        "execution": None,
    }
    assert "readback:price_action_outcome" in fixtures.blockers(receipt, "growth")
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "legacy_submitted",
        "wrong_from_status",
        "wrong_to_status",
        "wrong_reason",
        "wrong_correlation",
        "missing_actor",
        "missing_occurred_at",
    ],
)
def test_growth_priceops_invalid_status_or_history_transition_fails_runner_and_gate(
    fault: str,
) -> None:
    class InvalidPlanTransitionWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/priceops/plans/PLN-2001/submit" and resp.status == 200:
                if fault == "legacy_submitted":
                    self.plan["status"] = "submitted"
                    self.plan["status_history"][-1] = "submitted"
                    resp.payload["status"] = "submitted"
                    resp.payload["status_history"][-1] = "submitted"
                elif fault == "wrong_from_status":
                    self.plan["status_history"][-1]["from_status"] = "draft"
                    resp.payload["status_history"][-1]["from_status"] = "draft"
                elif fault == "wrong_to_status":
                    self.plan["status_history"][-1]["to_status"] = "submitted"
                    resp.payload["status_history"][-1]["to_status"] = "submitted"
                elif fault == "wrong_reason":
                    self.plan["status_history"][-1]["reason"] = "unrelated reason"
                    resp.payload["status_history"][-1]["reason"] = "unrelated reason"
                elif fault == "wrong_correlation":
                    self.plan["status_history"][-1]["correlation_id"] = "other-corr"
                    resp.payload["status_history"][-1]["correlation_id"] = "other-corr"
                elif fault == "missing_actor":
                    self.plan["status_history"][-1]["actor"] = ""
                    resp.payload["status_history"][-1]["actor"] = ""
                else:
                    self.plan["status_history"][-1]["occurred_at"] = ""
                    resp.payload["status_history"][-1]["occurred_at"] = ""
            return resp

    receipt, _, _ = fixtures.run(InvalidPlanTransitionWeb(), selection=["growth"])
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "FAILED"
    assert "readback:price_action_outcome" in fixtures.blockers(receipt, "growth")
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "tamper_case",
    [
        "delete_after_state",
        "null_after_state",
        "empty_after_state",
        "legacy_submitted_after_state",
        "tamper_history_reason",
        "tamper_history_correlation",
        "delete_previous_result_id",
        "null_previous_result_id",
        "mismatch_previous_result_id",
        "drop_captured_previous_report_id",
    ],
)
def test_resealed_growth_state_and_previous_result_id_are_enforced_at_gate(
    tamper_case: str,
) -> None:
    receipt, _, _ = fixtures.run()
    growth = receipt["journeys"]["growth"]
    if tamper_case == "delete_after_state":
        growth["after"].pop("state")
    elif tamper_case == "null_after_state":
        growth["after"]["state"] = None
    elif tamper_case == "empty_after_state":
        growth["after"]["state"] = {}
    elif tamper_case == "legacy_submitted_after_state":
        growth["after"]["state"]["status"] = "submitted"
        growth["after"]["state"]["status_history"][-1] = "submitted"
    elif tamper_case == "tamper_history_reason":
        growth["after"]["state"]["status_history"][-1]["reason"] = "forged reason"
    elif tamper_case == "tamper_history_correlation":
        growth["after"]["state"]["status_history"][-1]["correlation_id"] = "forged-corr"
    elif tamper_case == "delete_previous_result_id":
        growth["job_refs"][0].pop("previous_result_id")
    elif tamper_case == "null_previous_result_id":
        growth["job_refs"][0]["previous_result_id"] = None
    elif tamper_case == "mismatch_previous_result_id":
        growth["job_refs"][0]["previous_result_id"] = "ALR-999"
    else:
        growth["captured"].pop("previous_report_id")

    fixtures.reseal(receipt)
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "journey_id,fault,expected_check",
    [
        ("expansion", "decide_audit_id", "audit:decide"),
        ("expansion", "decide_scenario_id", "write:decide"),
        ("expansion", "decide_correlation_id", "write:decide"),
        ("expansion", "submit_audit_id", "audit:submit"),
        ("expansion", "submit_scenario_id", "write:submit"),
        ("expansion", "submit_correlation_id", "write:submit"),
        ("growth", "price_audit_id", "audit:price_action"),
        ("growth", "price_plan_id", "write:price_action"),
        ("growth", "price_correlation_id", "write:price_action"),
        ("operations", "triage_issue_id", "write:transition"),
        ("franchise", "report_correlation_id", "write:report"),
        ("intake", "decide_id", "write:decide"),
    ],
)
def test_write_response_id_or_audit_id_mismatch_fails_runner_and_gate(
    journey_id: str, fault: str, expected_check: str
) -> None:
    class MismatchedWriteResponseWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method != "POST" or resp.status >= 400:
                return resp
            if fault == "decide_audit_id" and path.endswith("/netplan/scenarios/NP-SCN-31/decide"):
                resp.payload["audit_event_id"] = "evt-9999"
            elif fault == "decide_scenario_id" and path.endswith("/netplan/scenarios/NP-SCN-31/decide"):
                resp.payload["scenario_id"] = "NP-SCN-99"
            elif fault == "decide_correlation_id" and path.endswith("/netplan/scenarios/NP-SCN-31/decide"):
                resp.payload["correlation_id"] = "corr-other"
            elif fault == "submit_audit_id" and path.endswith("/netplan/scenarios/NP-SCN-31/submit"):
                resp.payload["audit_event_id"] = "evt-9999"
            elif fault == "submit_scenario_id" and path.endswith("/netplan/scenarios/NP-SCN-31/submit"):
                resp.payload["scenario_id"] = "NP-SCN-99"
            elif fault == "submit_correlation_id" and path.endswith("/netplan/scenarios/NP-SCN-31/submit"):
                resp.payload["correlation_id"] = "corr-other"
            elif fault == "price_audit_id" and path.endswith("/priceops/plans/PLN-2001/submit"):
                resp.payload["audit_event_id"] = "evt-9999"
            elif fault == "price_plan_id" and path.endswith("/priceops/plans/PLN-2001/submit"):
                resp.payload["plan_id"] = "PLN-9902"
            elif fault == "price_correlation_id" and path.endswith("/priceops/plans/PLN-2001/submit"):
                resp.payload["correlation_id"] = "corr-other"
            elif fault == "triage_issue_id" and path.endswith("/store-ops/issues/SO-ISS-1001/triage"):
                resp.payload["issue"]["id"] = "SO-ISS-9901"
            elif fault == "report_correlation_id" and path.endswith("/franchisee/reports"):
                resp.payload["report"]["correlationId"] = "corr-other"
            elif fault == "decide_id" and path.endswith("/network-listings/intake/LI-6001/decide"):
                resp.payload["id"] = "LI-9906"
            return resp

    receipt, _, _ = fixtures.run(MismatchedWriteResponseWeb(), selection=[journey_id])
    entry = receipt["journeys"][journey_id]
    assert entry["status"] == "FAILED"
    assert expected_check in fixtures.blockers(receipt, journey_id)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "journey_id,capture_key",
    [
        ("expansion", "decide_audit_event_id"),
        ("expansion", "submit_audit_event_id"),
        ("growth", "price_action_audit_event_id"),
        ("governance", "governance_audit_id"),
        ("intake", "intake_audit_id"),
    ],
)
@pytest.mark.parametrize("mode", ["pop", "mismatch"])
def test_resealed_captured_write_audit_ids_are_enforced_at_gate(
    journey_id: str, capture_key: str, mode: str
) -> None:
    receipt, _, _ = fixtures.run()
    captured = receipt["journeys"][journey_id]["captured"]
    if mode == "pop":
        captured.pop(capture_key)
    else:
        captured[capture_key] = "evt-tampered"

    fixtures.reseal(receipt)
    assert f"business_journey:{journey_id}" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_native_adlift_system_actor_without_reason_stays_blocked_until_native_audit_fixed() -> None:
    class NativeAdliftGapWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status < 400:
                # Mirror apps/api/app/routes/adlift.py:193-215 (actor="system", no reason).
                for event in reversed(self.audit):
                    if event.get("event_type") == "adlift.incrementality_evaluated.v1":
                        event["actor"] = "system"
                        event["metadata"].pop("reason", None)
                        break
            return resp

    receipt, _, _ = fixtures.run(NativeAdliftGapWeb(), selection=["growth"])
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "FAILED"
    assert fixtures.blockers(receipt, "growth") == {"audit:adlift_job": "audit"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("missing", ["authorized_by", "authorization_ref", "both", "whitespace"])
def test_resealed_receipt_missing_scope_authorization_fields_is_blocked(missing: str) -> None:
    receipt, _, _ = fixtures.run()
    scope_auth = receipt["scope_authorization"]
    if missing == "authorized_by":
        scope_auth.pop("authorized_by")
    elif missing == "authorization_ref":
        scope_auth.pop("authorization_ref")
    elif missing == "both":
        scope_auth.pop("authorized_by")
        scope_auth.pop("authorization_ref")
    else:
        scope_auth["authorized_by"] = "   "
        scope_auth["authorization_ref"] = ""

    fixtures.reseal(receipt)
    assert receipt["evidence_class"] == "LIVE"
    assert fixtures.failing_checks(receipt) == {"business_journeys:scope_authorization"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "tamper_case",
    ["fail_tenant_binding", "drop_tenant_binding", "empty_checks", "malformed_check"],
)
def test_resealed_receipt_checks_consistency_enforced_at_gate(tamper_case: str) -> None:
    receipt, _, _ = fixtures.run()
    ops = receipt["journeys"]["operations"]
    if tamper_case == "fail_tenant_binding":
        for item in ops["checks"]:
            if item["name"] == "readback:readback_issue:tenant_binding":
                item["ok"] = False
                break
    elif tamper_case == "drop_tenant_binding":
        ops["checks"] = [
            item for item in ops["checks"] if item["name"] != "readback:readback_issue:tenant_binding"
        ]
    elif tamper_case == "empty_checks":
        ops["checks"] = []
    else:
        ops["checks"].append({"name": "extra:bad", "ok": "yes", "dependency": "business-data"})

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:operations"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "scope_class,option",
    [
        ("SIMULATED", []),
        ("SIMULATED", ["--evidence-class=LIVE"]),
        ("SIMULATED", ["--evidence-class", "LIVE"]),
        ("LIVE", ["--evidence-class=SIMULATED"]),
        ("LIVE", ["--evidence-class", "SIMULATED"]),
        ("UNKNOWN", []),
    ],
)
def test_main_refuses_scope_and_cli_evidence_class_conflict_without_touching_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope_class: str,
    option: list[str],
) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(fixtures.FULL_MANIFEST), encoding="utf-8")
    scope = fixtures.scope_document()
    scope["evidence_class"] = scope_class
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope), encoding="utf-8")

    live_receipt, _, _ = fixtures.run()
    live_bytes = (json.dumps(live_receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    live_default = tmp_path / "business-journeys-receipt.json"
    live_default.write_bytes(live_bytes)
    custom_live = tmp_path / "custom-live-receipt.json"
    custom_live.write_bytes(live_bytes)
    sim_default = tmp_path / "business-journeys-simulated-receipt.json"

    for key, value in fixtures.credential_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(fixtures.bj, "DEFAULT_OUTPUT", live_default)
    monkeypatch.setattr(fixtures.bj, "DEFAULT_SIMULATED_OUTPUT", sim_default)

    class NoNetworkGate:
        class UrllibHttpClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise AssertionError("network client must not be constructed on class conflict")

        @staticmethod
        def _normalize_origin(url: str, *, allow_http: bool = False) -> str:
            raise AssertionError("origin normalization must not run on class conflict")

    monkeypatch.setattr(fixtures.bj, "_load_gate_module", lambda: NoNetworkGate)

    write_attempts: list[Path] = []
    mkdir_attempts: list[Path] = []

    def forbid_write(self: Path, *args: Any, **kwargs: Any) -> int:
        write_attempts.append(self)
        raise AssertionError(f"write_text called unexpectedly for {self}")

    def forbid_mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
        mkdir_attempts.append(self)
        raise AssertionError(f"mkdir called unexpectedly for {self}")

    monkeypatch.setattr(Path, "write_text", forbid_write)
    monkeypatch.setattr(Path, "mkdir", forbid_mkdir)

    base_argv = [
        *option,
        "--release-manifest",
        str(manifest_path),
        "--expected-sha",
        fixtures.SHA,
        "--expected-manifest-digest",
        fixtures.DIGEST,
        "--scope",
        str(scope_path),
        "--web-url",
        fixtures.WEB_ORIGIN,
        "--api-url",
        "https://api.invalid",
    ]

    assert fixtures.bj.main(base_argv) == 1
    assert fixtures.bj.main([*base_argv, "--output", str(custom_live)]) == 1
    assert write_attempts == []
    assert mkdir_attempts == []
    assert live_default.read_bytes() == live_bytes
    assert custom_live.read_bytes() == live_bytes
    assert not sim_default.exists()


@pytest.mark.parametrize("tamper_value", ["ST-0999", "", None])
def test_operations_final_readback_wrong_or_missing_store_id_fails_runner_and_gate(
    tamper_value: str | None,
) -> None:
    class CrossStoreReadbackWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/operator/store-ops/issues/SO-ISS-1001"
                and resp.status == 200
                and resp.payload.get("issue", {}).get("status") == "triaged"
            ):
                if tamper_value is None:
                    resp.payload["issue"].pop("storeId", None)
                else:
                    resp.payload["issue"]["storeId"] = tamper_value
            return resp

    receipt, _, _ = fixtures.run(CrossStoreReadbackWeb())
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "FAILED"
    assert ops["captured"]["issue_store_id"] == "ST-0412"
    assert ops["before"]["state"]["issue.storeId"] == "ST-0412"
    assert ops["after"]["state"]["issue.storeId"] == tamper_value
    assert fixtures.blockers(receipt, "operations") == {
        "readback:readback_issue:scope_binding": "tenant-isolation"
    }
    assert "business_journey:operations" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("stage", ["initial_missing", "write_wrong_store"])
def test_operations_initial_missing_or_write_cross_store_id_is_rejected(stage: str) -> None:
    class StoreMismatchWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                stage == "initial_missing"
                and method == "GET"
                and path.endswith("/SO-ISS-1001")
                and resp.status == 200
            ):
                resp.payload["issue"]["storeId"] = ""
            elif (
                stage == "write_wrong_store"
                and method == "POST"
                and path.endswith("/triage")
                and resp.status == 200
            ):
                resp.payload["issue"]["storeId"] = "ST-0999"
            return resp

    receipt, web, _ = fixtures.run(StoreMismatchWeb(), selection=["operations"])
    ops = receipt["journeys"]["operations"]
    if stage == "initial_missing":
        assert ops["status"] == "BLOCKED"
        assert ops["requests"]["business_writes"] == 0
        assert not web.business_writes
    else:
        assert ops["status"] == "FAILED"
        assert fixtures.blockers(receipt, "operations") == {"write:transition": "business-write"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize("tamper_field", ["after_store", "before_store", "captured_store"])
def test_resealed_operations_store_id_mismatch_is_blocked(tamper_field: str) -> None:
    receipt, _, _ = fixtures.run()
    ops = receipt["journeys"]["operations"]
    if tamper_field == "after_store":
        ops["after"]["state"]["issue.storeId"] = "ST-0999"
    elif tamper_field == "before_store":
        ops["before"]["state"]["issue.storeId"] = "ST-0999"
    else:
        ops["captured"]["issue_store_id"] = "ST-0999"

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:operations"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_priceops_history_actor_mismatch_against_approved_principal_fails() -> None:
    denied_actor = fixtures.account_id(fixtures.ACTORS["growth"]["denied"])

    class DeniedHistoryActorWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/priceops/plans/PLN-2001/submit" and resp.status == 200:
                self.plan["status_history"][-1]["actor"] = denied_actor
                resp.payload["status_history"][-1]["actor"] = denied_actor
            return resp

    receipt, _, _ = fixtures.run(DeniedHistoryActorWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert fixtures.blockers(receipt, "growth") == {"readback:price_action_outcome": "durable-readback"}
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_growth_priceops_history_actor_tamper_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    denied_actor = fixtures.account_id(fixtures.ACTORS["growth"]["denied"])
    receipt["journeys"]["growth"]["after"]["state"]["status_history"][-1]["actor"] = denied_actor
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "journey_id,write_key",
    [("growth", "adlift_job"), ("expansion", "solve")],
)
def test_missing_authored_reason_for_adlift_or_solve_blocks_before_writes(
    journey_id: str, write_key: str
) -> None:
    scope = fixtures.scope_document()
    scope["journeys"][journey_id]["writes"][write_key]["body"].pop("reason", None)
    receipt, web, _ = fixtures.run(scope=scope, selection=[journey_id])
    entry = receipt["journeys"][journey_id]
    assert entry["status"] == "BLOCKED"
    assert entry["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "preflight:scope-authorization" in fixtures.blockers(receipt, journey_id)
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize(
    "journey_id,write_key,digest_key",
    [
        ("growth", "adlift_job", "adlift_job_reason_digest"),
        ("expansion", "solve", "solve_reason_digest"),
    ],
)
@pytest.mark.parametrize("mode", ["null_digest_unrelated_reason", "unrelated_reason_only"])
def test_resealed_null_or_mismatched_reason_digest_for_adlift_and_solve_is_blocked(
    journey_id: str, write_key: str, digest_key: str, mode: str
) -> None:
    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"][journey_id]
    if mode == "null_digest_unrelated_reason":
        entry["scope"]["authorized_outcomes"][digest_key] = None
    for ref in entry["audit_refs"]:
        if ref.get("write") == write_key:
            ref["reason"] = "Unrelated reason"
            break
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_adlift_missing_audit_reason_even_with_primary_actor_fails_without_default() -> None:
    class PrimaryMissingReasonAdliftWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: object) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status < 400:
                for event in reversed(self.audit):
                    if event.get("event_type") == "adlift.incrementality_evaluated.v1":
                        event["metadata"].pop("reason", None)
                        break
            return resp

    receipt, _, _ = fixtures.run(PrimaryMissingReasonAdliftWeb(), selection=["growth"])
    assert receipt["journeys"]["growth"]["status"] == "FAILED"
    assert fixtures.blockers(receipt, "growth") == {"audit:adlift_job": "audit"}
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize(
    "tamper_case",
    [
        "stage_failed",
        "audit_decision_reject",
        "audit_stage_failed",
        "audit_target_mismatch",
        "drop_captured_target_id",
        "mismatch_captured_target_id",
    ],
)
def test_resealed_intake_decision_stage_and_target_listing_consistency_is_enforced(
    tamper_case: str,
) -> None:
    receipt, _, _ = fixtures.run()
    intake = receipt["journeys"]["intake"]
    if tamper_case == "stage_failed":
        intake["after"]["state"]["stage"] = "FAILED"
    elif tamper_case == "audit_decision_reject":
        intake["after"]["state"]["auditEvents"][-1]["metadata"]["decision"] = "reject"
    elif tamper_case == "audit_stage_failed":
        intake["after"]["state"]["auditEvents"][-1]["metadata"]["stage"] = "FAILED"
    elif tamper_case == "audit_target_mismatch":
        intake["after"]["state"]["auditEvents"][-1]["metadata"]["targetListingId"] = "L-9999"
    elif tamper_case == "drop_captured_target_id":
        intake["captured"].pop("intake_target_listing_id")
    else:
        intake["captured"]["intake_target_listing_id"] = "L-9999"

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("tamper_case", ["denied_actor_and_subject", "wrong_subject", "wrong_url"])
def test_resealed_expansion_ui_check_actor_subject_url_must_match_scope(
    tamper_case: str,
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    ui_row = expansion["ui_checks"][0]
    if tamper_case == "denied_actor_and_subject":
        ui_row["actor"] = "denied"
        ui_row["subject"] = expansion["scope"]["actors"]["denied"]
    elif tamper_case == "wrong_subject":
        ui_row["subject"] = "someone.else"
    else:
        ui_row["url"] = "/operator?ws=store"

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "tamper_case",
    [
        "summary_status_blocked",
        "summary_statuses_missing_key",
        "argv_journey_equals",
        "argv_journey_split",
        "argv_journey_dangling",
        "argv_journey_unknown",
    ],
)
def test_resealed_summary_statuses_or_argv_journey_filter_is_blocked(tamper_case: str) -> None:
    receipt, _, _ = fixtures.run()
    if tamper_case == "summary_status_blocked":
        receipt["summary"]["statuses"]["growth"] = "BLOCKED"
    elif tamper_case == "summary_statuses_missing_key":
        receipt["summary"]["statuses"].pop("growth")
    elif tamper_case == "argv_journey_equals":
        receipt["command"]["argv"].append("--journey=operations")
    elif tamper_case == "argv_journey_split":
        receipt["command"]["argv"].extend(["--journey", "operations"])
    elif tamper_case == "argv_journey_dangling":
        receipt["command"]["argv"].append("--journey")
    else:
        receipt["command"]["argv"].append("--journey=unknown")

    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journeys:complete_selection"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("target", ["growth_plan_status", "operations_issue_status"])
def test_unhashable_state_status_in_live_payload_blocks_without_typeerror(target: str) -> None:
    web = fixtures.BusinessWeb()
    if target == "growth_plan_status":
        web.plan["status"] = ["optimized"]
        bad_journey = "growth"
        expected_blocker = "read:price_action_admission"
    else:
        web.issue["status"] = ["new"]
        bad_journey = "operations"
        expected_blocker = "read:transition_admission"

    receipt, _, _ = fixtures.run(web)
    expected_statuses = {
        j: "BLOCKED" if j == bad_journey else "PASSED" for j in fixtures.bj.JOURNEY_IDS
    }
    assert receipt["summary"]["statuses"] == expected_statuses
    assert receipt["summary"]["status"] == "BLOCKED"
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert expected_blocker in fixtures.blockers(receipt, bad_journey)
    assert receipt["journeys"][bad_journey]["requests"]["business_writes"] == 0
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["journeys"] == expected_statuses
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_non_string_solve_completed_at_is_blocked_without_keyerror() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["expansion"]["captured"]["solve_completed_at"] = ["x"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_post_solve_foreign_tenant_aborts_before_ui_submit_or_decide() -> None:
    class ForeignSolvedScenarioWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "solved"
            ):
                resp.payload["tenant_id"] = fixtures.FOREIGN_TENANT
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(ForeignSolvedScenarioWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "readback:solve_readback:tenant_binding"
    assert expansion["requests"]["business_writes"] == 2
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("fault", ["stale_solve", "wrong_candidate"])
def test_expansion_final_readback_stale_or_wrong_candidate_fails_runner_and_gate(
    fault: str,
) -> None:
    class BadApprovedNetPlanWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "approved"
            ):
                if fault == "stale_solve":
                    resp.payload["solve"]["is_stale"] = True
                else:
                    resp.payload["selected_candidate_id"] = "OTHER"
            return resp

    receipt, _, _ = fixtures.run(BadApprovedNetPlanWeb())
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("fault", ["stale_solve", "wrong_candidate", "wrong_solved_at"])
def test_resealed_expansion_stale_candidate_or_solved_at_is_blocked(fault: str) -> None:
    receipt, _, _ = fixtures.run()
    after_state = receipt["journeys"]["expansion"]["after"]["state"]
    if fault == "stale_solve":
        after_state["solve.is_stale"] = True
    elif fault == "wrong_candidate":
        after_state["selected_candidate_id"] = "OTHER"
    else:
        after_state["solve.solved_at"] = "1999-01-01T00:00:00Z"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_snapshot_ids", ["snap-other"]),
        ("model_version", "adlift-99"),
        ("feature_version", "fs-99"),
    ],
)
def test_growth_adlift_final_report_provenance_mismatch_fails_runner_and_gate(
    field: str, value: Any
) -> None:
    class MismatchedAdLiftReportWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == "/api/v1/adlift/reports/CMP-3001"
                and resp.status == 200
                and resp.payload.get("report_id") == "ALR-77"
            ):
                resp.payload[field] = value
            return resp

    receipt, _, _ = fixtures.run(MismatchedAdLiftReportWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert growth["first_failure"]["check"] == "job:durable_result"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "missing_fields",
    [
        ("campaign_configuration_revision",),
        ("declared_data_version",),
        ("campaign_configuration_revision", "declared_data_version"),
    ],
)
def test_growth_adlift_scope_missing_canonical_version_blocks_before_writes(
    missing_fields: tuple[str, ...],
) -> None:
    scope = fixtures.scope_document()
    campaign = scope["journeys"]["growth"]["writes"]["adlift_job"]["body"]["campaigns"][0]
    for field in missing_fields:
        campaign.pop(field, None)
    receipt, web, _ = fixtures.run(scope=scope, selection=["growth"])
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["requests"]["business_writes"] == 0
    assert not web.business_writes
    business_data_blockers = [
        b["detail"] for b in growth["blockers"] if b["dependency"] == "business-data"
    ]
    assert len(business_data_blockers) == len(missing_fields)
    for field in missing_fields:
        assert any(field in detail for detail in business_data_blockers)
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


@pytest.mark.parametrize(
    "target",
    [
        "job_ref_snapshots",
        "job_ref_model_version",
        "job_ref_revision",
        "scope_declared_data_version",
    ],
)
def test_resealed_growth_adlift_provenance_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    growth = receipt["journeys"]["growth"]
    if target == "job_ref_snapshots":
        growth["job_refs"][0]["source_snapshot_ids"] = ["snap-other"]
    elif target == "job_ref_model_version":
        growth["job_refs"][0]["model_version"] = "adlift-99"
    elif target == "job_ref_revision":
        growth["job_refs"][0]["campaign_configuration_revision"] = 999
    else:
        growth["scope"]["authorized_outcomes"]["adlift_campaign"]["declared_data_version"] = None
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_write_response_foreign_tenant_fails_runner_and_gate() -> None:
    class ForeignOpsWriteWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "POST"
                and path == "/api/v1/operator/store-ops/issues/SO-ISS-1001/triage"
                and resp.status == 200
            ):
                resp.payload["issue"]["tenantId"] = fixtures.FOREIGN_TENANT
            return resp

    receipt, _, _ = fixtures.run(ForeignOpsWriteWeb())
    operations = receipt["journeys"]["operations"]
    assert operations["status"] == "FAILED"
    assert operations["first_failure"]["check"] == "write:transition"
    assert "business_journey:operations" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_scope_missing_reason_and_note_blocks_before_writes() -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"] = {}
    receipt, web, _ = fixtures.run(scope=scope, selection=["operations"])
    operations = receipt["journeys"]["operations"]
    assert operations["status"] == "BLOCKED"
    assert operations["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "preflight:scope-authorization" in fixtures.blockers(receipt, "operations")
    assert fixtures.gate_report(receipt)["full_acceptance"]["status"] == "BLOCKED"


def test_resealed_operations_empty_transition_body_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["operations"]["scope"]["authorized_outcomes"]["transition_body"] = {}
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:operations"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "extra_argv,expected_check",
    [
        (["--expected-sha", "a" * 40], "business_journeys:release_sha"),
        ([f"--expected-sha={'a' * 40}"], "business_journeys:release_sha"),
        (["--expected-sha", fixtures.SHA, "--expected-sha", "a" * 40], "business_journeys:release_sha"),
        (["--expected-sha"], "business_journeys:release_sha"),
        (["--expected-manifest-digest", f"sha256:{'a' * 64}"], "business_journeys:manifest_digest"),
        ([f"--expected-manifest-digest=sha256:{'a' * 64}"], "business_journeys:manifest_digest"),
        (
            ["--expected-manifest-digest", fixtures.DIGEST, f"--expected-manifest-digest=sha256:{'a' * 64}"],
            "business_journeys:manifest_digest",
        ),
        (["--expected-manifest-digest"], "business_journeys:manifest_digest"),
    ],
)
def test_resealed_cli_release_binding_mismatch_is_blocked(
    extra_argv: list[str], expected_check: str
) -> None:
    receipt, _, _ = fixtures.run()
    receipt["command"]["argv"].extend(extra_argv)
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {expected_check}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "command_args",
    [
        [],
        ["--expected-sha", fixtures.SHA, "--expected-manifest-digest", fixtures.DIGEST],
        [f"--expected-sha={fixtures.SHA}", f"--expected-manifest-digest={fixtures.DIGEST}"],
    ],
)
def test_omitted_or_matching_cli_release_binding_passes_full_gate(
    command_args: list[str],
) -> None:
    receipt, _, _ = fixtures.run(
        command=[fixtures.bj.RUNNER_PATH, "--evidence-class", "LIVE", *command_args]
    )
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize("selected_candidate_id", [None, "OTHER"])
def test_expansion_post_solve_native_null_selected_candidate_passes_and_other_fails(
    selected_candidate_id: str | None,
) -> None:
    class SolvedCandidateWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "solved"
            ):
                resp.payload["selected_candidate_id"] = selected_candidate_id
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(SolvedCandidateWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    report = fixtures.gate_report(receipt)
    if selected_candidate_id is None:
        assert expansion["status"] == "PASSED"
        assert fixtures.failing_checks(receipt) == set()
        assert report["full_acceptance"]["status"] == "PASSED"
        assert report["release_profile"]["full_product_acceptance_claimed"] is True
    else:
        assert expansion["status"] == "FAILED"
        assert expansion["first_failure"]["check"] == "write:solve:fresh_projection"
        assert ui.calls == []
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
            for method, path, _ in web.calls
        )
        assert "business_journey:expansion" in fixtures.failing_checks(receipt)
        assert report["full_acceptance"]["status"] == "BLOCKED"
        assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("selected_candidate_id", "OTHER"),
        ("status", "rejected"),
        ("status", "solved"),
        ("model_version", "wrong-version"),
    ],
)
def test_expansion_submit_response_mismatch_aborts_before_decide(
    field: str, value: Any
) -> None:
    class BadSubmitResponseWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31/submit"
                and resp.status == 200
            ):
                resp.payload[field] = value
            return resp

    receipt, web, _ = fixtures.run(BadSubmitResponseWeb())
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:submit"
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith("/decide")
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault_key,fault_val",
    [
        ("selected_candidate_id", None),
        ("selected_candidate_id", "OTHER"),
        ("status", "solved"),
        ("tenant_id", fixtures.FOREIGN_TENANT),
        ("solve.model_version", "wrong-version"),
        ("solve.scenario_id", "NP-SCN-99"),
    ],
)
def test_expansion_post_submit_readback_mismatch_aborts_before_decide(
    fault_key: str, fault_val: Any
) -> None:
    class BadSubmitReadbackWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and self.writes_to("/netplan/scenarios/NP-SCN-31/submit")
                and not self.writes_to("/netplan/scenarios/NP-SCN-31/decide")
            ):
                if fault_key.startswith("solve."):
                    resp.payload["solve"][fault_key.split(".", 1)[1]] = fault_val
                else:
                    resp.payload[fault_key] = fault_val
            return resp

    receipt, web, _ = fixtures.run(BadSubmitReadbackWeb())
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith("/decide")
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_version", "wrong-version"),
        ("scenario_id", "NP-SCN-99"),
    ],
)
def test_expansion_approved_readback_solve_metadata_mismatch_fails_runner_and_gate(
    field: str, value: str
) -> None:
    class BadApprovedSolveWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "approved"
            ):
                resp.payload["solve"][field] = value
            return resp

    receipt, _, _ = fixtures.run(BadApprovedSolveWeb())
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "after_solve_model_version",
        "after_solve_scenario_id",
        "after_model_version",
        "before_solve_model_version",
        "before_solve_scenario_id",
        "captured_model_version",
    ],
)
def test_resealed_expansion_solve_metadata_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "after_solve_model_version":
        expansion["after"]["state"]["solve.model_version"] = "wrong-version"
    elif target == "after_solve_scenario_id":
        expansion["after"]["state"]["solve.scenario_id"] = "NP-SCN-99"
    elif target == "after_model_version":
        expansion["after"]["state"]["model_version"] = "wrong-version"
    elif target == "before_solve_model_version":
        expansion["before"]["state"]["solve.model_version"] = "wrong-version"
    elif target == "before_solve_scenario_id":
        expansion["before"]["state"]["solve.scenario_id"] = "NP-SCN-99"
    else:
        expansion["captured"]["scenario_model_version"] = "wrong-version"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_adlift_extra_unauthorized_report_fails_runner_and_gate() -> None:
    class ExtraAdLiftReportWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/adlift/incrementality-jobs/ALJ-77"
                and resp.status == 200
            ):
                extra = deepcopy(resp.payload["reports"][0])
                extra["campaign_id"] = "CMP-other"
                extra["report_id"] = "ALR-other"
                resp.payload["reports"].append(extra)
            return resp

    receipt, _, _ = fixtures.run(ExtraAdLiftReportWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert growth["first_failure"]["check"] == "job:business_result"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    ["version_mismatch", "content_mismatch", "missing_version", "bool_version"],
)
def test_growth_adlift_report_version_or_content_mismatch_fails_runner_and_gate(
    fault: str,
) -> None:
    class BadAdLiftReportContentWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/adlift/incrementality-jobs/ALJ-77"
                and resp.status == 200
            ):
                if fault == "version_mismatch":
                    resp.payload["reports"][0]["report_version"] = 2
                elif fault == "content_mismatch":
                    resp.payload["reports"][0]["report_version"] = 2
                    resp.payload["reports"][0]["incremental_revenue"] = 123.0
                elif fault == "missing_version":
                    resp.payload["reports"][0].pop("report_version", None)
                else:
                    resp.payload["reports"][0]["report_version"] = True
            if (
                method == "GET"
                and path == "/api/v1/adlift/reports/CMP-3001"
                and resp.status == 200
                and resp.payload.get("report_id") == "ALR-77"
            ):
                if fault == "version_mismatch":
                    resp.payload["report_version"] = 3
                elif fault == "content_mismatch":
                    resp.payload["report_version"] = 2
                    resp.payload["incremental_revenue"] = 999.0
            return resp

    receipt, _, _ = fixtures.run(BadAdLiftReportContentWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "job_report_count",
        "job_report_campaign_ids",
        "report_version",
        "report_version_bool",
        "report_sha256",
        "prov_report_version",
        "prov_report_sha256",
    ],
)
def test_resealed_growth_adlift_report_set_version_or_digest_tamper_is_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run()
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    if target == "job_report_count":
        ref["job_report_count"] = 2
    elif target == "job_report_campaign_ids":
        ref["job_report_campaign_ids"] = ["CMP-3001", "CMP-other"]
    elif target == "report_version":
        ref["report_version"] = 3
    elif target == "report_version_bool":
        ref["report_version"] = True
    elif target == "report_sha256":
        ref["report_sha256"] = f"sha256:{'0' * 64}"
    elif target == "prov_report_version":
        ref["job_report_provenance"]["report_version"] = 3
    else:
        ref["job_report_provenance"]["report_sha256"] = f"sha256:{'0' * 64}"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("stage", ["solved_get", "solve_post", "all_stages"])
def test_expansion_simulated_lease_provenance_aborts_before_next_step(stage: str) -> None:
    lease_exec_meta = {
        "enforced": True,
        "max_lease_overlap_days": 30,
        "simulated_data_only": True,
        "data_provenance": "SIMULATED_ONLY",
        "validation_notice": "Validated on SIMULATED pilot lease data only; not real-data or live validation.",
        "evidence_snapshot_ids": ["lease-sim-snap-1"],
    }
    lease_proj = {
        "simulatedDataOnly": True,
        "dataProvenance": "SIMULATED_ONLY",
        "validationNotice": "Validated on SIMULATED pilot lease data only; not real-data or live validation.",
        "evidenceSnapshotIds": ["lease-sim-snap-1"],
    }

    class SimulatedLeaseWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and (stage == "all_stages" or (stage == "solved_get" and resp.payload.get("status") == "solved"))
            ):
                resp.payload.setdefault("solve", {}).setdefault("execution_metadata", {})[
                    "lease_admissibility"
                ] = deepcopy(lease_exec_meta)
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
                and stage in {"solve_post", "all_stages"}
            ):
                resp.payload["store"]["netPlanScenarios"][0]["leaseDataProvenance"] = deepcopy(
                    lease_proj
                )
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(SimulatedLeaseWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    if stage == "all_stages":
        assert expansion["first_failure"]["check"] == "read:read_scenario:live"
        assert expansion["preflight_passed"] is False
        assert expansion["requests"]["business_writes"] == 0
    else:
        assert expansion["first_failure"]["check"] == "write:solve:live_lease_provenance"
    assert (
        "SIMULATED_ONLY" in expansion["first_failure"]["detail"]
        or "simulated_data_only" in expansion["first_failure"]["detail"]
        or "simulatedDataOnly" in expansion["first_failure"]["detail"]
        or "lease" in expansion["first_failure"]["detail"].lower()
    )
    for other_id, other in receipt["journeys"].items():
        if other_id != "expansion":
            assert other["status"] == "PASSED"
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_authoritative_lease_and_priceops_simulated_business_state_pass() -> None:
    class AuthoritativeLeaseWeb(fixtures.BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.plan.update(status="candidate", status_history=[], optimization=None)
            self.scenario["solve"]["execution_metadata"] = {
                "lease_admissibility": {
                    "enforced": True,
                    "max_lease_overlap_days": 30,
                    "simulated_data_only": False,
                    "data_provenance": "AUTHORITATIVE",
                    "validation_notice": "Evaluated against non-simulated lease contract records.",
                    "evidence_snapshot_ids": ["lease-auth-1"],
                }
            }

        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                resp.payload["store"]["netPlanScenarios"][0]["leaseDataProvenance"] = {
                    "simulatedDataOnly": False,
                    "dataProvenance": "AUTHORITATIVE",
                    "validationNotice": "Evaluated against non-simulated lease contract records.",
                    "evidenceSnapshotIds": ["lease-auth-1"],
                }
            return resp

    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["price_action"] = {
        "action": "simulate",
        "body": {"reason": "Demand and margin simulation"},
    }
    receipt, _, _ = fixtures.run(AuthoritativeLeaseWeb(), scope=scope)
    assert receipt["journeys"]["growth"]["after"]["state"]["status"] == "simulated"
    assert set(receipt["summary"]["statuses"].values()) == {"PASSED"}
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize("target", ["after_solve_lease", "captured_lease"])
def test_resealed_expansion_simulated_lease_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "after_solve_lease":
        expansion["after"]["state"]["solve.execution_metadata.lease_admissibility"] = {
            "simulated_data_only": True,
            "data_provenance": "SIMULATED_ONLY",
        }
    else:
        expansion["captured"]["solve_lease_provenance"] = {
            "simulatedDataOnly": True,
            "dataProvenance": "SIMULATED_ONLY",
        }
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    ["job_model_version", "job_infeasible", "row_stale", "row_infeasible"],
)
def test_expansion_bad_solve_projection_aborts_before_ui_submit_or_decide(fault: str) -> None:
    class BadSolveProjectionWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                if fault == "job_model_version":
                    resp.payload["store"]["netPlanJob"]["modelVersion"] = "wrong-version"
                elif fault == "job_infeasible":
                    resp.payload["store"]["netPlanJob"]["status"] = "infeasible"
                elif fault == "row_stale":
                    resp.payload["store"]["netPlanScenarios"][0]["isStale"] = True
                else:
                    resp.payload["store"]["netPlanScenarios"][0]["isInfeasible"] = True
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(BadSolveProjectionWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:projection_validity"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "stage,field",
    [
        ("solved", "unmodelled_constraint_classes"),
        ("pending_approval", "unmodelled_constraint_classes"),
        ("approved", "unmodelled_constraint_classes"),
        ("pending_approval", "modelled_constraint_classes"),
        ("approved", "modelled_constraint_classes"),
    ],
)
def test_expansion_get_constraint_class_mismatch_fails_before_next_step(
    stage: str, field: str
) -> None:
    class BadDisclosureClassWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == stage
            ):
                resp.payload["solve"]["result"][field] = ["OTHER"]
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(BadDisclosureClassWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    if stage == "solved":
        assert ui.calls == []
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
            for method, path, _ in web.calls
        )
    elif stage == "pending_approval":
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith("/decide")
            for method, path, _ in web.calls
        )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "after_unmodelled",
        "after_modelled",
        "captured_solver_status",
        "captured_is_stale",
        "captured_solve_model_version",
    ],
)
def test_resealed_expansion_projection_or_disclosure_class_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "after_unmodelled":
        expansion["after"]["state"]["solve.result.unmodelled_constraint_classes"] = ["OTHER"]
    elif target == "after_modelled":
        expansion["after"]["state"]["solve.result.modelled_constraint_classes"] = ["OTHER"]
    elif target == "captured_solver_status":
        expansion["captured"]["solve_solver_status"] = "infeasible"
    elif target == "captured_is_stale":
        expansion["captured"]["solve_is_stale"] = True
    else:
        expansion["captured"]["solve_model_version"] = "wrong-version"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("bad_candidate", [[], {}])
def test_expansion_post_solve_unhashable_selected_candidate_fails_cleanly_without_crashing(
    bad_candidate: Any,
) -> None:
    class UnhashableCandidateWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "solved"
            ):
                resp.payload["selected_candidate_id"] = deepcopy(bad_candidate)
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(UnhashableCandidateWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:fresh_projection"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    for other_id, other in receipt["journeys"].items():
        if other_id != "expansion":
            assert other["status"] == "PASSED"
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


class _SyncAdLiftPostWeb(fixtures.BusinessWeb):
    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        resp = deepcopy(super().request(method, path, **kwargs))
        if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status == 202:
            resp.payload["status"] = "succeeded"
            resp.payload["created"] = True
            resp.payload["reports"] = [deepcopy(self.report)]
        return resp


def test_growth_adlift_sync_post_matching_gets_passes_full_gate() -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    assert set(receipt["summary"]["statuses"].values()) == {"PASSED"}
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    assert ref["post_report_count"] == 1
    assert ref["post_report_campaign_ids"] == ["CMP-3001"]
    assert ref["post_report_provenance"] == ref["job_report_provenance"]
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize(
    "fault",
    ["wrong_report_id", "wrong_campaign_id", "created_false", "extra_report"],
)
def test_growth_adlift_sync_post_mismatch_fails_runner_and_gate(fault: str) -> None:
    class BadSyncAdLiftWeb(_SyncAdLiftPostWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status == 202:
                if fault == "wrong_report_id":
                    resp.payload["reports"][0]["report_id"] = "ALR-other"
                elif fault == "wrong_campaign_id":
                    resp.payload["reports"][0]["campaign_id"] = "CMP-other"
                elif fault == "created_false":
                    resp.payload["created"] = False
                else:
                    extra = deepcopy(resp.payload["reports"][0])
                    extra["campaign_id"] = "CMP-other"
                    extra["report_id"] = "ALR-other"
                    resp.payload["reports"].append(extra)
            return resp

    receipt, _, _ = fixtures.run(BadSyncAdLiftWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    expected_check = {
        "wrong_report_id": "job:business_result", "created_false": "write:adlift_job",
    }.get(fault, SYNC_RESULT)
    assert growth["first_failure"]["check"] == expected_check
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("new_version", [2, 3])
def test_growth_adlift_non_increasing_report_version_fails_runner_and_gate(
    new_version: int,
) -> None:
    class NonIncreasingVersionWeb(fixtures.BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.report["report_version"] = 3

        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs" and resp.status == 202:
                self.report["report_version"] = new_version
            return resp

    receipt, _, _ = fixtures.run(NonIncreasingVersionWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert growth["first_failure"]["check"] == "job:business_result"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("sync_post", [False, True])
@pytest.mark.parametrize("field", ["treatment_store_ids", "control_store_ids"])
def test_growth_adlift_foreign_store_scope_fails_runner_and_gate(
    sync_post: bool, field: str
) -> None:
    base = _SyncAdLiftPostWeb if sync_post else fixtures.BusinessWeb

    class ForeignStoreAdLiftWeb(base):  # type: ignore[valid-type, misc]
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs":
                self.report[field] = ["ST-0999"]
            return deepcopy(super().request(method, path, **kwargs))

    receipt, _, _ = fixtures.run(ForeignStoreAdLiftWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    expected_check = "write:adlift_job:sync_result" if sync_post else "job:business_result"
    assert growth["first_failure"]["check"] == expected_check
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("missing_key", ["treatment_store_ids", "candidate_control_store_ids"])
def test_growth_adlift_missing_campaign_store_scope_blocks_preflight_zero_writes(
    missing_key: str,
) -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["adlift_job"]["body"]["campaigns"][0].pop(missing_key)
    receipt, web, _ = fixtures.run(scope=scope, selection=["growth"])
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["preflight_passed"] is False
    assert growth["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "business_journey:growth" in fixtures.failing_checks(receipt)


@pytest.mark.parametrize(
    "target",
    [
        "previous_report_version",
        "treatment_store_ids",
        "control_store_ids",
        "post_report_provenance",
    ],
)
def test_resealed_growth_adlift_version_and_store_scope_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    if target == "previous_report_version":
        ref["previous_report_version"] = 2
    elif target == "treatment_store_ids":
        ref["treatment_store_ids"] = ["ST-0999"]
    elif target == "control_store_ids":
        ref["control_store_ids"] = ["ST-0999"]
    else:
        ref["post_report_provenance"]["report_id"] = "ALR-other"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_split_scenario_and_production_solver_versions_pass_full_gate() -> None:
    assert fixtures.bj.NETPLAN_PRODUCTION_SOLVER_VERSION == NETPLAN_PRODUCTION_SOLVER_VERSION
    web = fixtures.BusinessWeb()
    assert web.scenario["solver_version"] == "netplan-ortools-mip-v1"
    ui = fixtures.OfflineUi()
    receipt, _, _ = fixtures.run(web, ui=ui)
    assert set(receipt["summary"]["statuses"].values()) == {"PASSED"}
    expansion = receipt["journeys"]["expansion"]
    assert expansion["captured"]["scenario_solver_version"] == "netplan-ortools-mip-v1"
    assert expansion["captured"]["solve_solver_version"] == NETPLAN_PRODUCTION_SOLVER_VERSION
    assert expansion["captured"]["solve_authoritative_contract_version"] == NETPLAN_PRODUCTION_SOLVER_VERSION
    assert expansion["after"]["state"]["solver_version"] == "netplan-ortools-mip-v1"
    assert expansion["after"]["state"]["solve.result.solver_version"] == NETPLAN_PRODUCTION_SOLVER_VERSION
    assert expansion["after"]["state"]["solve.result.solver_status"] == "optimal"
    assert expansion["after"]["state"]["solve.result.infeasible"] is False
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize(
    "forged_version",
    ["netplan-ortools-mip-v1", "netplan-ortools-cp-sat-v2"],
)
def test_expansion_forged_consistent_wrong_solver_version_receipt_blocked(
    forged_version: str,
) -> None:
    receipt, _, _ = fixtures.run(fixtures.BusinessWeb(), ui=fixtures.OfflineUi())
    assert fixtures.failing_checks(receipt) == set()
    expansion = receipt["journeys"]["expansion"]
    assert expansion["captured"]["scenario_solver_version"] == "netplan-ortools-mip-v1"
    expansion["captured"]["solve_solver_version"] = forged_version
    expansion["captured"]["solve_authoritative_contract_version"] = forged_version
    expansion["after"]["state"]["solve.result.solver_version"] = forged_version
    expansion["after"]["state"][
        "solve.execution_metadata.engines.authoritative.contract_version"
    ] = forged_version
    expansion["captured"]["approver_readback"]["identity"] = deepcopy(expansion["after"])
    fixtures.reseal(receipt)
    assert (
        fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["expansion"], expansion
        )
        != []
    )
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "stage,fault,value",
    [
        ("solved", "solver_status", "infeasible"),
        ("solved", "infeasible", True),
        ("solved", "solver_version", "wrong-version"),
        ("solved", "auth_contract_version", "wrong-version"),
        ("solved", "auth_status", "infeasible"),
        ("solved", "scenario_solver_version", "wrong-version"),
        ("pending_approval", "solver_version", "wrong-version"),
        ("pending_approval", "solver_status", "infeasible"),
        ("pending_approval", "auth_contract_version", "wrong-version"),
        ("approved", "solver_status", "infeasible"),
        ("approved", "solver_version", "wrong-version"),
        ("approved", "auth_status", "infeasible"),
    ],
)
def test_expansion_get_solve_result_or_engine_contradiction_stops_and_blocks(
    stage: str, fault: str, value: Any
) -> None:
    class BadSolveResultGetWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == stage
            ):
                if fault in {"solver_status", "infeasible", "solver_version"}:
                    resp.payload["solve"]["result"][fault] = value
                elif fault == "auth_contract_version":
                    resp.payload["solve"]["execution_metadata"]["engines"]["authoritative"][
                        "contract_version"
                    ] = value
                elif fault == "auth_status":
                    resp.payload["solve"]["execution_metadata"]["engines"]["authoritative"][
                        "status"
                    ] = value
                else:
                    resp.payload["solver_version"] = value
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(BadSolveResultGetWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    expected_check = {
        "solved": "write:solve:fresh_projection",
        "pending_approval": "write:submit:fresh_projection",
        "approved": "readback:written_record_identity",
    }[stage]
    assert expansion["first_failure"]["check"] == expected_check
    if stage == "solved":
        assert ui.calls == []
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
            for method, path, _ in web.calls
        )
    elif stage == "pending_approval":
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith("/decide")
            for method, path, _ in web.calls
        )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_projection_row_solver_version_mismatch_aborts_before_ui() -> None:
    class MismatchedSolverVersionWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                resp.payload["store"]["netPlanScenarios"][0]["solverVersion"] = "wrong-version"
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(MismatchedSolverVersionWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:projection_validity"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target,value",
    [
        ("after_solver_status", "infeasible"),
        ("after_solver_version", "wrong-version"),
        ("after_infeasible", True),
        ("after_auth_contract", "wrong-version"),
        ("after_auth_status", "infeasible"),
        ("after_scenario_solver_version", "wrong-version"),
        ("captured_solve_solver_version", "wrong-version"),
    ],
)
def test_resealed_expansion_solve_result_and_engine_tamper_is_blocked(
    target: str, value: Any
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "after_solver_status":
        expansion["after"]["state"]["solve.result.solver_status"] = value
    elif target == "after_solver_version":
        expansion["after"]["state"]["solve.result.solver_version"] = value
    elif target == "after_infeasible":
        expansion["after"]["state"]["solve.result.infeasible"] = value
    elif target == "after_auth_contract":
        expansion["after"]["state"][
            "solve.execution_metadata.engines.authoritative.contract_version"
        ] = value
    elif target == "after_auth_status":
        expansion["after"]["state"]["solve.execution_metadata.engines.authoritative.status"] = value
    elif target == "after_scenario_solver_version":
        expansion["after"]["state"]["solver_version"] = value
    else:
        expansion["captured"]["solve_solver_version"] = value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_initial_adlift_report_foreign_treatment_store_blocks_zero_writes() -> None:
    class ForeignInitialTreatmentWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/adlift/reports/CMP-3001"
                and resp.status == 200
                and resp.payload.get("report_id") == "ALR-76"
            ):
                resp.payload["treatment_store_ids"] = ["ST-0999"]
            return resp

    receipt, web, _ = fixtures.run(ForeignInitialTreatmentWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["first_failure"]["check"] == "read:read_adlift_report:treatment_scope"
    assert growth["requests"]["business_writes"] == 0
    assert not web.writes_to("/priceops/")
    assert not web.writes_to("/adlift/")
    for other_id, other in receipt["journeys"].items():
        if other_id != "growth":
            assert other["status"] == "PASSED"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("sync_post", [False, True])
def test_growth_adlift_empty_control_store_ids_fails_runner_and_gate(sync_post: bool) -> None:
    base = _SyncAdLiftPostWeb if sync_post else fixtures.BusinessWeb

    class EmptyControlStoreAdLiftWeb(base):  # type: ignore[valid-type, misc]
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs":
                self.report["control_store_ids"] = []
            return deepcopy(super().request(method, path, **kwargs))

    receipt, _, _ = fixtures.run(EmptyControlStoreAdLiftWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    expected_check = "write:adlift_job:sync_result" if sync_post else "job:business_result"
    assert growth["first_failure"]["check"] == expected_check
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("empty_report_controls", [False, True])
def test_growth_adlift_empty_authorized_candidate_controls_blocks_zero_writes(
    empty_report_controls: bool,
) -> None:
    class OptionalEmptyReportWeb(_SyncAdLiftPostWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if (
                empty_report_controls
                and method == "POST"
                and path == "/api/v1/adlift/incrementality-jobs"
            ):
                self.report["control_store_ids"] = []
            return deepcopy(super().request(method, path, **kwargs))

    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["adlift_job"]["body"]["campaigns"][0][
        "candidate_control_store_ids"
    ] = []
    receipt, web, _ = fixtures.run(OptionalEmptyReportWeb(), scope=scope, selection=["growth"])
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["preflight_passed"] is False
    assert growth["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    ["previous_treatment_store_ids", "empty_control_store_ids", "empty_candidate_controls"],
)
def test_resealed_growth_adlift_initial_treatment_and_empty_controls_are_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    growth = receipt["journeys"]["growth"]
    if target == "previous_treatment_store_ids":
        growth["captured"]["previous_treatment_store_ids"] = ["ST-0999"]
    elif target == "empty_control_store_ids":
        ref = growth["job_refs"][0]
        ref["control_store_ids"] = []
        ref["job_report_provenance"]["control_store_ids"] = []
        ref["post_report_provenance"]["control_store_ids"] = []
    else:
        growth["scope"]["authorized_outcomes"]["adlift_campaign"][
            "candidate_control_store_ids"
        ] = []
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("bad_value", [[], {}])
@pytest.mark.parametrize(
    "target", ["captured_solve_solver_status", "after_solve_result_solver_status"]
)
def test_resealed_expansion_unhashable_solver_status_is_blocked_without_crashing(
    target: str, bad_value: Any
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "captured_solve_solver_status":
        expansion["captured"]["solve_solver_status"] = deepcopy(bad_value)
    else:
        expansion["after"]["state"]["solve.result.solver_status"] = deepcopy(bad_value)
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("fault", ["remove_exec_meta_on_solved_get", "empty_exec_meta_and_mip_v1"])
def test_expansion_missing_or_non_production_execution_metadata_blocks_before_ui(
    fault: str,
) -> None:
    class NonProdSolveWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if (
                fault == "empty_exec_meta_and_mip_v1"
                and method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
            ):
                resp = deepcopy(super().request(method, path, **kwargs))
                if resp.status == 200:
                    self.scenario["solve"]["execution_metadata"] = {}
                    self.scenario["solve"]["result"]["solver_version"] = "netplan-ortools-mip-v1"
                    resp.payload["store"]["netPlanJob"]["solverVersion"] = "netplan-ortools-mip-v1"
                    resp.payload["store"]["netPlanScenarios"][0][
                        "solverVersion"
                    ] = "netplan-ortools-mip-v1"
                    resp.payload["auditEvent"]["metadata"][
                        "solverVersion"
                    ] = "netplan-ortools-mip-v1"
                return resp
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                fault == "remove_exec_meta_on_solved_get"
                and method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == "solved"
            ):
                resp.payload["solve"].pop("execution_metadata", None)
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(NonProdSolveWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    expected_check = (
        "write:solve:fresh_projection"
        if fault == "remove_exec_meta_on_solved_get"
        else "write:solve:projection_validity"
    )
    assert expansion["first_failure"]["check"] == expected_check
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_unchanged_canonical_solved_at_aborts_before_ui_and_blocks_gate() -> None:
    web = fixtures.BusinessWeb()
    web.scenario["solve"]["solved_at"] = fixtures.NOW
    assert web.rebalance["netPlanJob"] is None
    ui = fixtures.OfflineUi()
    receipt, _, _ = fixtures.run(web, ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:fresh_projection"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target,value",
    [
        ("pop_solve_execution_mode", None),
        ("pop_solve_authoritative_contract_version", None),
        ("solve_solver_version", "netplan-ortools-mip-v1"),
        ("after_exec_meta_model_version", "wrong-model"),
    ],
)
def test_resealed_expansion_missing_or_wrong_production_solver_binding_is_blocked(
    target: str, value: Any
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "pop_solve_execution_mode":
        expansion["captured"].pop("solve_execution_mode", None)
    elif target == "pop_solve_authoritative_contract_version":
        expansion["captured"].pop("solve_authoritative_contract_version", None)
    elif target == "solve_solver_version":
        expansion["captured"]["solve_solver_version"] = value
    else:
        expansion["after"]["state"]["solve.execution_metadata.model_version"] = value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_franchise_initial_wrong_subject_blocks_zero_writes() -> None:
    web = fixtures.BusinessWeb()
    web.store["meta"]["scope"]["subjectId"] = fixtures.account_id(
        fixtures.ACTORS["operations"]["primary"]
    )
    receipt, _, _ = fixtures.run(web)
    franchise = receipt["journeys"]["franchise"]
    assert franchise["status"] == "BLOCKED"
    assert franchise["first_failure"]["check"] == "read:read_own_store:scope_binding"
    assert franchise["requests"]["business_writes"] == 0
    assert not web.writes_to("/franchisee/reports")
    assert "business_journey:franchise" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_franchise_final_get_extra_foreign_report_fails_runner_and_gate() -> None:
    class ExtraForeignReportWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path.startswith("/api/v1/operator/shell/franchisee?storeId=ST-0412")
                and resp.status == 200
                and resp.payload.get("reports")
            ):
                foreign_row = deepcopy(resp.payload["reports"][0])
                foreign_row["reportId"] = "FR-other"
                foreign_row["storeId"] = "ST-0999"
                resp.payload["reports"].append(foreign_row)
            return resp

    receipt, _, _ = fixtures.run(ExtraForeignReportWeb())
    franchise = receipt["journeys"]["franchise"]
    assert franchise["status"] == "FAILED"
    assert franchise["first_failure"]["check"] == "readback:readback_own_store:scope_binding"
    assert "business_journey:franchise" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("target", ["extra_foreign_store_row", "wrong_subject_scope"])
def test_resealed_franchise_foreign_row_or_subject_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    franchise = receipt["journeys"]["franchise"]
    if target == "extra_foreign_store_row":
        foreign_row = deepcopy(franchise["after"]["state"]["reports"][0])
        foreign_row["reportId"] = "FR-other"
        foreign_row["storeId"] = "ST-0999"
        franchise["after"]["state"]["reports"].append(foreign_row)
    else:
        franchise["after"]["state"]["meta.scope.subjectId"] = fixtures.account_id(
            fixtures.ACTORS["operations"]["primary"]
        )
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:franchise"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_priceops_mutated_item_store_on_final_get_fails_runner_and_gate() -> None:
    class MutatedPlanItemsWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/priceops/plans/PLN-2001"
                and resp.status == 200
                and resp.payload.get("status") == "pending_approval"
            ):
                resp.payload["items"][0]["store_id"] = "ST-0999"
            return resp

    receipt, _, _ = fixtures.run(MutatedPlanItemsWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    assert growth["first_failure"]["check"] == "readback:price_action_outcome"
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_growth_priceops_mutated_items_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["growth"]["after"]["state"]["items"][0]["store_id"] = "ST-0999"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("sync_post", [False, True])
@pytest.mark.parametrize("target", ["matched_controls", "report_card"])
def test_growth_adlift_foreign_matched_controls_or_report_card_fails_runner_and_gate(
    sync_post: bool, target: str
) -> None:
    base = _SyncAdLiftPostWeb if sync_post else fixtures.BusinessWeb

    class ForeignAdLiftDetailWeb(base):  # type: ignore[valid-type, misc]
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs":
                if target == "matched_controls":
                    self.report["matched_controls"][0]["control_store_id"] = "ST-0999"
                else:
                    self.report["report_card"]["controlStores"] = ["ST-0999"]
            return deepcopy(super().request(method, path, **kwargs))

    receipt, _, _ = fixtures.run(ForeignAdLiftDetailWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    expected_check = "write:adlift_job:sync_result" if sync_post else "job:business_result"
    assert growth["first_failure"]["check"] == expected_check
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    ["foreign_matched_controls", "unhashable_matched_controls", "foreign_report_card_controls"],
)
def test_resealed_growth_adlift_matched_controls_or_report_card_tamper_is_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    if target == "foreign_matched_controls":
        ref["matched_controls"][0]["control_store_id"] = "ST-0999"
    elif target == "unhashable_matched_controls":
        ref["matched_controls"] = [["x"]]
    else:
        ref["report_card_control_stores"] = ["ST-0999"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_rebalance_audit_wrong_scenario_id_fails_runner_and_gate() -> None:
    class WrongScenarioAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                for ev in reversed(self.audit):
                    if ev.get("event_type") == "rebalance.netplan.solved":
                        ev["metadata"]["scenarioId"] = "NP-OTHER"
                        break
            return resp

    receipt, _, _ = fixtures.run(WrongScenarioAuditWeb())
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "audit:solve"
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_expansion_solve_audit_ref_wrong_scenario_id_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    solve_ref = next(ref for ref in expansion["audit_refs"] if ref["write"] == "solve")
    solve_ref["scenario_id"] = "NP-OTHER"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_governance_final_get_changed_entity_ref_fails_runner_and_gate() -> None:
    class ChangedEntityRefWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/operator/governance/snapshot"
                and resp.status == 200
                and resp.payload.get("decisions")
            ):
                resp.payload["approvals"][0]["entityRef"] = "ISS-2"
            return resp

    receipt, _, _ = fixtures.run(ChangedEntityRefWeb())
    governance = receipt["journeys"]["governance"]
    assert governance["status"] == "FAILED"
    assert governance["first_failure"]["check"] == "readback:governance_written_decision"
    assert "business_journey:governance" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_resealed_governance_changed_entity_ref_is_blocked() -> None:
    receipt, _, _ = fixtures.run()
    receipt["journeys"]["governance"]["after"]["state"][
        "approvals[id={record.approval_id}].entityRef"
    ] = "ISS-2"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:governance"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_scope_uses_native_storeops_triage_submission_and_real_service_passes_full_gate() -> None:
    from apps.api.app.routes.operator_modules.store_ops import StoreOpsTransitionPayload
    from modules.opsboard.application.store_ops import StoreOpsService, _review_submission
    from modules.opsboard.domain.store_ops_reviews import TriageSubmission
    from shared.audit import InMemoryAuditLog

    scope = fixtures.scope_document()
    body = scope["journeys"]["operations"]["writes"]["transition"]["body"]
    decoded = StoreOpsTransitionPayload.model_validate(body).model_dump(exclude_none=True)
    submission = _review_submission(
        TriageSubmission, {"id": "SO-ISS-1001", "storeId": "ST-0412"}, decoded
    )
    assert submission.notes == body["notes"]

    audit_log = InMemoryAuditLog()
    primary_actor_id = fixtures.account_id(fixtures.ACTORS["operations"]["primary"])
    service = StoreOpsService(audit_log=audit_log, actor_subject_id=primary_actor_id)
    original = service.snapshot()["issues"][0]

    class RealTriageWeb(fixtures.BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.issue = {**original, "tenantId": fixtures.TENANT}

        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if method == "POST" and path.endswith("/triage") and resp.status == 200:
                corr = kwargs["headers"]["x-correlation-id"]
                self.audit = [
                    row
                    for row in self.audit
                    if not (
                        row.get("correlation_id") == corr
                        and row.get("event_type") == "operator.store_ops.issue_transition"
                    )
                ]
                written = service.transition_issue(
                    issue_id=original["id"],
                    action_type="triage",
                    payload=StoreOpsTransitionPayload.model_validate(kwargs["body"]).model_dump(
                        exclude_none=True
                    ),
                    correlation_id=corr,
                )
                latest_event = audit_log.list_events()[-1]
                self.audit.append(
                    {
                        "event_id": latest_event.event_id,
                        "event_type": latest_event.event_type,
                        "actor": primary_actor_id,
                        "action": latest_event.action,
                        "resource": latest_event.resource,
                        "outcome": latest_event.outcome,
                        "correlation_id": latest_event.correlation_id,
                        "metadata": {
                            **latest_event.metadata,
                            "tenant_id": fixtures.TENANT,
                            "actor_subject_id": primary_actor_id,
                        },
                    }
                )
                self.issue = {**written["issue"], "tenantId": fixtures.TENANT}
                resp.payload = {
                    "issue": deepcopy(self.issue),
                    "auditEvent": deepcopy(written["auditEvent"]),
                }
            return resp

    scope["journeys"]["operations"]["records"]["issue_id"] = original["id"]
    receipt, _, _ = fixtures.run(RealTriageWeb(), scope=scope)
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "PASSED"
    assert len(ops["after"]["state"]["issue.workflowRecords"]) == 1
    assert ops["audit_refs"][0]["reason"] == body["notes"]
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize(
    "bad_body",
    [
        {"note": "Field lead to inspect the chiller"},
        {"reason": "Field lead to inspect the chiller"},
    ],
)
def test_operations_non_native_triage_field_blocks_preflight_zero_writes(
    bad_body: dict[str, Any],
) -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"] = bad_body
    receipt, web, _ = fixtures.run(scope=scope, selection=["operations"])
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "BLOCKED"
    assert ops["preflight_passed"] is False
    assert ops["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "preflight:scope-authorization" in fixtures.blockers(receipt, "operations")
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "missing_workflow_records",
        "wrong_workflow_audit_id",
        "wrong_audit_event_id",
        "wrong_actor_subject_id",
        "wrong_submission_notes",
        "wrong_review_record_hash",
    ],
)
def test_operations_missing_or_tampered_workflow_record_or_audit_hash_fails_runner_and_gate(
    fault: str,
) -> None:
    class TamperedOpsWorkflowWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/store-ops/issues/SO-ISS-1001/triage"
                and resp.status == 200
            ):
                if fault == "missing_workflow_records":
                    resp.payload["issue"]["workflowRecords"] = []
                    self.issue["workflowRecords"] = []
                elif fault == "wrong_workflow_audit_id":
                    resp.payload["auditEvent"]["id"] = "AUD-OPS-999"
                elif fault == "wrong_audit_event_id":
                    for ev in reversed(self.audit):
                        if ev.get("event_type") == "operator.store_ops.issue_transition":
                            ev["event_id"] = "evt-9999"
                            break
                elif fault == "wrong_actor_subject_id":
                    resp.payload["issue"]["workflowRecords"][-1]["actorSubjectId"] = fixtures.account_id(
                        fixtures.ACTORS["operations"]["denied"]
                    )
                    self.issue["workflowRecords"][-1]["actorSubjectId"] = fixtures.account_id(
                        fixtures.ACTORS["operations"]["denied"]
                    )
                elif fault == "wrong_submission_notes":
                    resp.payload["issue"]["workflowRecords"][-1]["submission"]["notes"] = "Wrong notes"
                    self.issue["workflowRecords"][-1]["submission"]["notes"] = "Wrong notes"
                else:
                    for ev in reversed(self.audit):
                        if ev.get("event_type") == "operator.store_ops.issue_transition":
                            ev["metadata"]["reviewRecordHash"] = "0" * 64
                            break
            return resp

    receipt, _, _ = fixtures.run(TamperedOpsWorkflowWeb())
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "FAILED"
    expected_check = (
        "audit:transition"
        if fault in {"wrong_audit_event_id", "wrong_review_record_hash"}
        else "write:transition:review_record"
    )
    assert ops["first_failure"]["check"] == expected_check
    assert "business_journey:operations" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "workflow_records_notes",
        "transition_review_record_hash",
        "transition_audit_event_id",
        "workflow_audit_id",
        "audit_ref_review_record_hash",
    ],
)
def test_resealed_operations_tampered_workflow_record_or_audit_hash_is_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run()
    ops = receipt["journeys"]["operations"]
    if target == "workflow_records_notes":
        ops["after"]["state"]["issue.workflowRecords"][-1]["submission"]["notes"] = "Tampered"
    elif target == "transition_review_record_hash":
        ops["captured"]["transition_review_record_hash"] = "0" * 64
    elif target == "transition_audit_event_id":
        ops["captured"]["transition_audit_event_id"] = "evt-9999"
    elif target == "workflow_audit_id":
        ops["captured"]["workflow_audit_id"] = "AUD-OPS-999"
    else:
        ops["audit_refs"][0]["review_record_hash"] = "0" * 64
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:operations"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_adlift_scope_passes_native_adcampaign_and_match_controls() -> None:
    from modules.adlift.domain.incrementality import AdCampaign, match_controls

    campaign_payload = fixtures.journey_scopes()["growth"]["writes"]["adlift_job"]["body"][
        "campaigns"
    ][0]
    campaign = AdCampaign.from_mapping(campaign_payload)
    assert campaign.campaign_id == "CMP-3001"
    matches, _ = match_controls(campaign)
    assert len(matches) == 1
    assert matches[0].treatment_store_id == "ST-0412"
    assert matches[0].control_store_id == "ST-0413"


@pytest.mark.parametrize(
    "fault",
    [
        "missing_pre_period_start",
        "inverted_dates",
        "empty_observations",
        "foreign_obs_store",
        "missing_obs_snapshot_ids",
    ],
)
def test_growth_adlift_invalid_native_dates_or_observations_blocks_zero_writes(
    fault: str,
) -> None:
    scope = fixtures.scope_document()
    campaign = scope["journeys"]["growth"]["writes"]["adlift_job"]["body"]["campaigns"][0]
    if fault == "missing_pre_period_start":
        campaign.pop("pre_period_start")
    elif fault == "inverted_dates":
        campaign["pre_period_end"] = "2026-09-20"
    elif fault == "empty_observations":
        campaign["observations"] = []
    elif fault == "foreign_obs_store":
        campaign["observations"][0]["store_id"] = "ST-0999"
    else:
        campaign["observations"][0]["source_snapshot_ids"] = []
    receipt, web, _ = fixtures.run(scope=scope, selection=["growth"])
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["preflight_passed"] is False
    assert growth["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "preflight:business-data" in fixtures.blockers(receipt, "growth")
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "source,bad_ts",
    [
        ("scenario", "2026-10-08T07:00:00+00:00"),
        ("scenario", "2026-10-08T08:00:00Z"),
        ("rebalance", "2026-10-08T07:00:00+00:00"),
        ("rebalance", "2026-10-08T08:00:00Z"),
    ],
)
def test_expansion_non_strictly_later_solved_at_aborts_before_ui(
    source: str, bad_ts: str
) -> None:
    web = fixtures.BusinessWeb()
    if source == "scenario":
        web.scenario["solve"]["solved_at"] = bad_ts
    else:
        web.rebalance["netPlanJob"] = {"id": web.scenario["scenario_id"], "completedAt": bad_ts}
    ui = fixtures.OfflineUi()
    receipt, _, _ = fixtures.run(web, ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:fresh_projection"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("stage", ["solved", "pending_approval", "approved"])
def test_expansion_get_changed_options_by_entity_fails_and_blocks(stage: str) -> None:
    class ChangedOptionsWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/netplan/scenarios/NP-SCN-31"
                and resp.status == 200
                and resp.payload.get("status") == stage
            ):
                resp.payload["options_by_entity"] = {"RB-OTHER": ["C-1"]}
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(ChangedOptionsWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    expected_check = {
        "solved": "write:solve:fresh_projection",
        "pending_approval": "write:submit:fresh_projection",
        "approved": "readback:written_record_identity",
    }[stage]
    assert expansion["first_failure"]["check"] == expected_check
    if stage == "solved":
        assert ui.calls == []
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
            for method, path, _ in web.calls
        )
    elif stage == "pending_approval":
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith("/decide")
            for method, path, _ in web.calls
        )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_expansion_solve_post_audit_event_wrong_scenario_id_aborts_before_ui() -> None:
    class WrongSolvePostAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                resp.payload["auditEvent"]["metadata"]["scenarioId"] = "NP-OTHER"
            return resp

    ui = fixtures.OfflineUi()
    receipt, web, _ = fixtures.run(WrongSolvePostAuditWeb(), ui=ui)
    expansion = receipt["journeys"]["expansion"]
    assert expansion["status"] == "FAILED"
    assert expansion["first_failure"]["check"] == "write:solve:workflow_audit"
    assert expansion["first_failure"]["dependency"] == "audit"
    assert ui.calls == []
    assert not any(
        method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
        for method, path, _ in web.calls
    )
    assert "business_journey:expansion" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "equal_offset_before_solved_at",
        "later_previous_completed_at",
        "after_options_by_entity",
        "missing_solve_workflow_audit_id",
    ],
)
def test_resealed_expansion_timestamp_options_and_workflow_audit_tamper_is_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "equal_offset_before_solved_at":
        expansion["before"]["state"]["solve.solved_at"] = "2026-10-08T07:00:00+00:00"
    elif target == "later_previous_completed_at":
        expansion["captured"]["previous_solve_completed_at"] = "2026-10-08T08:00:00Z"
    elif target == "after_options_by_entity":
        expansion["after"]["state"]["options_by_entity"] = {"RB-OTHER": ["C-1"]}
    else:
        expansion["captured"].pop("solve_workflow_audit_id", None)
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "journey_id,event_type,meta_key,bad_value,expected_check",
    [
        (
            "operations",
            "operator.store_ops.issue_transition",
            "actor_subject_id",
            fixtures.account_id(fixtures.ACTORS["operations"]["denied"]),
            "audit:transition",
        ),
        (
            "growth",
            "priceops.submitted.v1",
            "plan_id",
            "PLN-9902",
            "audit:price_action",
        ),
        (
            "expansion",
            "netplan.submitted",
            "scenario_id",
            "NP-OTHER",
            "audit:submit",
        ),
        (
            "expansion",
            "netplan.approved",
            "scenario_id",
            "NP-OTHER",
            "audit:decide",
        ),
    ],
)
def test_platform_audit_metadata_identity_or_entity_mismatch_fails_runner_and_gate(
    journey_id: str,
    event_type: str,
    meta_key: str,
    bad_value: str,
    expected_check: str,
) -> None:
    class TamperedAuditMetaWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if method == "POST" and resp.status < 400:
                for ev in reversed(self.audit):
                    if ev.get("event_type") == event_type:
                        ev["metadata"][meta_key] = bad_value
                        break
            return resp

    receipt, _, _ = fixtures.run(TamperedAuditMetaWeb())
    row = receipt["journeys"][journey_id]
    assert row["status"] == "FAILED"
    assert row["first_failure"]["check"] == expected_check
    assert f"business_journey:{journey_id}" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "journey_id,write_name,field,bad_value",
    [
        (
            "operations",
            "transition",
            "actor_subject_id",
            fixtures.account_id(fixtures.ACTORS["operations"]["denied"]),
        ),
        ("operations", "transition", "issue_id", "ISS-OTHER"),
        ("growth", "price_action", "plan_id", "PLN-9902"),
        ("expansion", "submit", "scenario_id", "NP-OTHER"),
        ("expansion", "decide", "scenario_id", "NP-OTHER"),
    ],
)
def test_resealed_audit_ref_metadata_binding_tamper_is_blocked(
    journey_id: str, write_name: str, field: str, bad_value: str
) -> None:
    receipt, _, _ = fixtures.run()
    ref = next(
        item
        for item in receipt["journeys"][journey_id]["audit_refs"]
        if item.get("write") == write_name
    )
    ref[field] = bad_value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("sync_post", [False, True])
@pytest.mark.parametrize(
    "fault",
    [
        "estimator_model_version",
        "estimator_execution_mode",
        "estimator_library",
        "non_native_model_version",
        "non_native_feature_version",
    ],
)
def test_growth_adlift_non_native_version_or_estimator_metadata_fails(
    sync_post: bool, fault: str
) -> None:
    base = _SyncAdLiftPostWeb if sync_post else fixtures.BusinessWeb

    class BadEstimatorAdLiftWeb(base):  # type: ignore[valid-type, misc]
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            if method == "POST" and path == "/api/v1/adlift/incrementality-jobs":
                if fault == "estimator_model_version":
                    self.report["estimator_metadata"]["model_version"] = "wrong-version"
                elif fault == "estimator_execution_mode":
                    self.report["estimator_metadata"]["execution_mode"] = "offline"
                elif fault == "estimator_library":
                    self.report["estimator_metadata"]["library"] = "custom"
                elif fault == "non_native_model_version":
                    self.report["model_version"] = "adlift-1"
                else:
                    self.report["feature_version"] = "fs-14"
            return deepcopy(super().request(method, path, **kwargs))

    receipt, _, _ = fixtures.run(BadEstimatorAdLiftWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "FAILED"
    expected_check = "write:adlift_job:sync_result" if sync_post else "job:business_result"
    assert growth["first_failure"]["check"] == expected_check
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_growth_initial_adlift_report_inconsistent_controls_blocks_zero_writes() -> None:
    class InconsistentInitialControlsWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "GET"
                and path == "/api/v1/adlift/reports/CMP-3001"
                and resp.status == 200
                and resp.payload.get("report_id") == "ALR-76"
            ):
                resp.payload["control_store_ids"] = []
                resp.payload["report_card"]["controlStores"] = ["ST-0999"]
            return resp

    receipt, web, _ = fixtures.run(InconsistentInitialControlsWeb())
    growth = receipt["journeys"]["growth"]
    assert growth["status"] == "BLOCKED"
    assert growth["first_failure"]["check"] == "read:read_adlift_report:treatment_scope"
    assert "control_store_ids=[]" in growth["first_failure"]["detail"]
    assert "report_card.controlStores=['ST-0999']" in growth["first_failure"]["detail"]
    assert growth["requests"]["business_writes"] == 0
    assert not web.writes_to("/priceops/")
    assert not web.writes_to("/adlift/")
    assert "business_journey:growth" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    ["estimator_model_version", "estimator_execution_mode", "previous_control_store_ids"],
)
def test_resealed_growth_adlift_native_estimator_or_initial_controls_tamper_is_blocked(
    target: str,
) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    growth = receipt["journeys"]["growth"]
    ref = growth["job_refs"][0]
    if target == "estimator_model_version":
        ref["estimator_model_version"] = "wrong-version"
    elif target == "estimator_execution_mode":
        ref["estimator_execution_mode"] = "offline"
    else:
        growth["captured"]["previous_control_store_ids"] = []
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault,expected_check",
    [
        ("version", "readback:intake_decision_outcome"),
        ("targetListingId", "readback:intake_decision_outcome"),
        ("audit_id", "audit:intake_decision"),
    ],
)
def test_intake_decide_post_response_mismatch_with_get_fails_runner_and_gate(
    fault: str, expected_check: str
) -> None:
    class MismatchedIntakePostWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-listings/intake/LI-6001/decide"
                and resp.status == 200
            ):
                if fault == "version":
                    resp.payload["version"] = 99
                elif fault == "targetListingId":
                    resp.payload["matchResult"]["targetListingId"] = "L-OTHER"
                else:
                    resp.payload["auditEvents"][-1]["id"] = "AUD-OTHER"
            return resp

    receipt, _, _ = fixtures.run(MismatchedIntakePostWeb())
    intake = receipt["journeys"]["intake"]
    assert intake["status"] == "FAILED"
    assert intake["first_failure"]["check"] == expected_check
    assert "business_journey:intake" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("fault", ["wrong_actor_subject_id", "ambiguous_actor"])
def test_intake_policy_initial_transition_actor_mismatch_fails_runner_and_gate(
    fault: str,
) -> None:
    web = fixtures.BusinessWeb()
    first = web.policy_intake["processing_history"]["items"][0]
    if fault == "wrong_actor_subject_id":
        first["actor_subject_id"] = fixtures.account_id(fixtures.ACTORS["intake"]["denied"])
    else:
        first["service_principal"] = "native-intake-source-policy"
    receipt, _, _ = fixtures.run(web)
    intake = receipt["journeys"]["intake"]
    assert intake["status"] == "FAILED"
    assert intake["first_failure"]["check"] == "policy:blocked_source_rejected"
    assert "business_journey:intake" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "target",
    [
        "intake_post_version",
        "intake_post_target_listing_id",
        "intake_post_audit_id",
        "policy_first_actor",
    ],
)
def test_resealed_intake_post_and_policy_actor_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    intake = receipt["journeys"]["intake"]
    if target == "intake_post_version":
        intake["captured"]["intake_post_version"] = 99
    elif target == "intake_post_target_listing_id":
        intake["captured"]["intake_post_target_listing_id"] = "L-OTHER"
    elif target == "intake_post_audit_id":
        intake["captured"]["intake_post_audit_id"] = "AUD-OTHER"
    else:
        intake["policy_outcome"]["transitions"][0]["actor_subject_id"] = fixtures.account_id(
            fixtures.ACTORS["intake"]["denied"]
        )
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_explicit_wrong_store_id_in_body_blocks_zero_writes() -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["storeId"] = "ST-0999"
    receipt, web, _ = fixtures.run(scope=scope, selection=["operations"])
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "BLOCKED"
    assert ops["preflight_passed"] is False
    assert ops["first_failure"]["check"] == "read:transition_store_binding"
    assert ops["requests"]["business_writes"] == 0
    assert not web.business_writes
    assert "business_journey:operations" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_triage_unpersisted_severity_fails_runner_and_gate() -> None:
    class UnpersistedSeverityWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if method == "POST" and path.endswith("/triage") and resp.status == 200:
                self.issue["severity"] = "low"
                resp.payload["issue"]["severity"] = "low"
            return resp

    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["severity"] = "critical"
    receipt, _, _ = fixtures.run(UnpersistedSeverityWeb(), scope=scope)
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "FAILED"
    assert ops["first_failure"]["check"] == "readback:transition_outcome"
    assert "business_journey:operations" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_operations_triage_persisted_severity_and_matching_store_id_passes_full_gate() -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["storeId"] = "ST-0412"
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["severity"] = "critical"
    receipt, _, _ = fixtures.run(scope=scope)
    ops = receipt["journeys"]["operations"]
    assert ops["status"] == "PASSED"
    assert ops["after"]["state"]["issue.severity"] == "critical"
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


@pytest.mark.parametrize("target", ["after_severity", "body_store_id"])
def test_resealed_operations_severity_and_store_id_tamper_is_blocked(target: str) -> None:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["storeId"] = "ST-0412"
    scope["journeys"]["operations"]["writes"]["transition"]["body"]["severity"] = "critical"
    receipt, _, _ = fixtures.run(scope=scope)
    ops = receipt["journeys"]["operations"]
    if target == "after_severity":
        ops["after"]["state"]["issue.severity"] = "low"
    else:
        ops["scope"]["authorized_outcomes"]["transition_body"]["storeId"] = "ST-0999"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:operations"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


# ---------------------------------------------------------------------------
# Review round 14: one changed HTTP reply (or one resealed field) per case,
# always over run_journeys -> verify_receipt -> evaluate_gate, six journeys.
# ---------------------------------------------------------------------------


class _OneReplyWeb(fixtures.BusinessWeb):
    """Change matching replies only; the double's own state stays truthful."""

    def __init__(self, method: str, path: str, change: Any, when: Any = None) -> None:
        super().__init__()
        self.target = (method, path)
        self.change = change
        self.when = when or (lambda payload: True)
        self.changed = 0

    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        resp = deepcopy(super().request(method, path, **kwargs))
        if (method, path) == self.target and resp.status < 400 and self.when(resp.payload):
            self.change(resp.payload)
            self.changed += 1
        return resp


def _assert_gate_refuses(receipt: dict[str, Any], journey_id: str) -> None:
    assert f"business_journey:{journey_id}" in fixtures.failing_checks(receipt)
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def _assert_only_journey_fails(
    receipt: dict[str, Any], journey_id: str, check: str, *, status: str = "FAILED"
) -> None:
    """The first failure is named and the five other journeys still complete."""

    assert receipt["summary"]["statuses"] == {
        other: status if other == journey_id else "PASSED" for other in fixtures.bj.JOURNEY_IDS
    }
    assert receipt["journeys"][journey_id]["first_failure"]["check"] == check
    _assert_gate_refuses(receipt, journey_id)


def _assert_full(receipt: dict[str, Any]) -> None:
    assert set(receipt["summary"]["statuses"].values()) == {"PASSED"}, {
        j: row["blockers"] for j, row in receipt["journeys"].items()
    }
    assert fixtures.failing_checks(receipt) == set()
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "PASSED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


PLAN_PATH = "/api/v1/priceops/plans/PLN-2001"
APPROVER = fixtures.account_id(fixtures.ACTORS["growth"]["primary"])


def _pending_plan(web: fixtures.BusinessWeb) -> fixtures.BusinessWeb:
    web.plan["status"] = "pending_approval"
    web.plan["status_history"].append(
        {
            "from_status": "optimized",
            "to_status": "pending_approval",
            "actor": web.plan["created_by"],
            "reason": "submitted for pilot approval",
            "occurred_at": fixtures.NOW,
            "correlation_id": "offline-prior-submit",
        }
    )
    return web


def _approved_plan(web: fixtures.BusinessWeb) -> fixtures.BusinessWeb:
    """The pending plan, approved by an account other than its creator."""

    _pending_plan(web)
    number = len(web.plan["approvals"]) + 1
    web.plan["approvals"].append(
        {
            "decision_id": f"pricing-approval-{number}",
            "plan_id": web.plan["plan_id"],
            "actor_id": APPROVER,
            "decision": "approved",
            "decision_reason": "pilot approval",
            "approved_at": fixtures.NOW,
            "policy_version": "brand-pricing-policy-v1",
        }
    )
    web.plan["status"] = "approved_for_pilot"
    web.plan["status_history"].append(
        {
            "from_status": "pending_approval",
            "to_status": "approved_for_pilot",
            "actor": APPROVER,
            "reason": "pilot approval",
            "occurred_at": fixtures.NOW,
            "correlation_id": "offline-prior-approve",
        }
    )
    return web


def _second_round(web: fixtures.BusinessWeb) -> fixtures.BusinessWeb:
    """The same plan, optimized again after an earlier approved and measured round."""

    _approved_plan(web)
    plan = web.plan
    earlier = "2026-09-30T07:00:00Z"
    for row in plan["status_history"]:
        row["occurred_at"] = earlier
    plan["approvals"][0].update(approved_at=earlier, decision_id="pricing-approval-earlier")
    steps = ("approved_for_pilot", "active", "observing", "evaluated", "adjust", "simulated",
             "optimized")
    for before, after in zip(steps, steps[1:], strict=False):
        plan["status_history"].append(
            {
                "from_status": before, "to_status": after, "actor": APPROVER,
                "reason": "second round", "correlation_id": f"offline-second-{after}",
                "occurred_at": fixtures.NOW if after in {"simulated", "optimized"} else earlier,
            }
        )
    plan["status"] = "optimized"
    return web


def _approve_scope(decision: str = "approved", **body: Any) -> dict[str, Any]:
    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["price_action"] = {
        "action": "approve",
        "body": {
            "decision": decision,
            "reason": "pilot approval",
            "actor_id": APPROVER,
            **body,
        },
    }
    return scope


@pytest.mark.parametrize("decision,status", [("approved", "approved_for_pilot"), ("rejected", "stop")])
def test_growth_independent_approval_passes_full_gate(decision: str, status: str) -> None:
    web = _pending_plan(_second_round(fixtures.BusinessWeb()))
    [prior] = deepcopy(web.plan["approvals"])
    receipt, _, _ = fixtures.run(web, scope=_approve_scope(decision))
    _assert_full(receipt)
    growth = receipt["journeys"]["growth"]
    record = growth["captured"]["price_approval_record"]
    assert growth["after"]["state"]["status"] == status
    assert growth["after"]["state"]["approvals"] == [prior, record]
    assert record["actor_id"] == APPROVER and record["decision"] == decision
    ref = next(row for row in growth["audit_refs"] if row["write"] == "price_action")
    assert ref["decision_id"] == record["decision_id"]


@pytest.mark.parametrize("creator", [APPROVER, APPROVER.upper(), None, "", "system"])
def test_growth_self_or_unverified_creator_approval_blocks_before_any_write(creator: Any) -> None:
    web = _pending_plan(fixtures.BusinessWeb())
    web.plan["created_by"] = creator
    receipt, _, _ = fixtures.run(web, scope=_approve_scope())
    _assert_only_journey_fails(
        receipt, "growth", "read:price_action_separation", status="BLOCKED"
    )
    assert receipt["journeys"]["growth"]["requests"]["business_writes"] == 0
    assert not web.writes_to("/priceops/") and not web.writes_to("/adlift/")


def test_growth_approval_rules_match_the_native_service_and_record() -> None:
    from types import SimpleNamespace

    from modules.priceops.application.pricing import PriceOpsService
    from modules.priceops.domain.pricing import ApprovalRecord

    assert set(fixtures.bj.PRICEOPS_APPROVAL_FIELDS) == {
        name for name in ApprovalRecord.__dataclass_fields__
    }
    author = fixtures.account_id("pricing.author")
    for decision in ("approved", "approve", "rejected", "reject"):
        for creator in (author, APPROVER, None):
            service = SimpleNamespace(
                production_required=True,
                _require_plan=lambda _plan_id, creator=creator: SimpleNamespace(created_by=creator),
            )
            native = PriceOpsService.approval_actor_blockers(
                service, "PLN-2001", APPROVER, decision=decision
            )
            assert fixtures.bj.priceops_separation_ok(decision, creator, APPROVER) is (not native)


@pytest.mark.parametrize(
    "body",
    [
        {"actor_id": fixtures.account_id("pricing.author")},
        {"reason": " pilot approval "},
        {"reason": ""},
        {"decision": "request_revision"},
        {"actor": APPROVER},
    ],
)
def test_growth_approval_scope_must_follow_the_native_payload(body: dict[str, Any]) -> None:
    web = _pending_plan(fixtures.BusinessWeb())
    receipt, _, _ = fixtures.run(web, scope=_approve_scope(**body))
    _assert_only_journey_fails(
        receipt, "growth", "preflight:scope-authorization", status="BLOCKED"
    )
    assert not web.writes_to("/priceops/")


@pytest.mark.parametrize(
    "fault",
    ["missing_decision_id", "other_actor", "other_plan", "other_decision", "other_reason", "bad_time"],
)
def test_growth_approve_response_must_be_this_decision(fault: str) -> None:
    key, value = {
        "missing_decision_id": ("decision_id", None),
        "other_actor": ("actor_id", fixtures.account_id("pricing.author")),
        "other_plan": ("plan_id", "PLN-9902"),
        "other_decision": ("decision", "rejected"),
        "other_reason": ("decision_reason", "another reason"),
        "bad_time": ("approved_at", "0001-01-01T00:00:00+01:00"),
    }[fault]
    web = _pending_plan(
        _OneReplyWeb("POST", f"{PLAN_PATH}/approve", lambda payload: payload.update({key: value}))
    )
    receipt, _, _ = fixtures.run(web, scope=_approve_scope())
    assert web.changed == 1
    _assert_only_journey_fails(
        receipt,
        "growth",
        "write:price_action" if fault == "other_plan" else "write:price_action:approval_record",
    )
    # A refused approval never goes on to start the AdLift job.
    assert not [
        call
        for call in web.writes_to("/adlift/")
        if call[2] == fixtures.ACTORS["growth"]["marketer"]
    ]


@pytest.mark.parametrize(
    "fault",
    ["not_persisted", "other_decision_id", "other_actor", "other_reason", "other_time",
     "duplicated", "prior_rewritten", "creator_rewritten"],
)
def test_growth_final_get_must_serve_exactly_the_new_approval(fault: str) -> None:
    def change(plan: dict[str, Any]) -> None:
        rows = plan["approvals"]
        if fault == "not_persisted":
            rows.clear()
        elif fault == "duplicated":
            rows.append(deepcopy(rows[-1]))
        elif fault == "prior_rewritten":
            rows.insert(0, {**rows[-1], "decision_id": "pricing-approval-unexplained"})
        elif fault == "creator_rewritten":
            plan["created_by"] = fixtures.account_id("someone.else")
        else:
            rows[-1].update(
                {
                    "other_decision_id": {"decision_id": "pricing-approval-other"},
                    "other_actor": {"actor_id": fixtures.account_id("pricing.author")},
                    "other_reason": {"decision_reason": "another reason"},
                    "other_time": {"approved_at": "2026-10-08T06:59:59Z"},
                }[fault]
            )

    web = _pending_plan(
        _OneReplyWeb("GET", PLAN_PATH, change, lambda plan: plan["status"] == "approved_for_pilot")
    )
    receipt, _, _ = fixtures.run(web, scope=_approve_scope())
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")


def test_growth_submit_must_not_change_approvals() -> None:
    web = _OneReplyWeb(
        "GET",
        PLAN_PATH,
        lambda plan: plan["approvals"].append({"decision_id": "pricing-approval-x"}),
        lambda plan: plan["status"] == "pending_approval",
    )
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")


@pytest.mark.parametrize("fault", ["decision_id", "missing_decision_id", "actor", "native_no_reason"])
def test_growth_approval_audit_must_name_this_decision(fault: str) -> None:
    class ApprovalAuditWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == f"{PLAN_PATH}/approve" and resp.status < 400:
                event = next(
                    e for e in reversed(self.audit) if e["event_type"] == "priceops.approved.v1"
                )
                if fault == "decision_id":
                    event["metadata"]["decision_id"] = "pricing-approval-other"
                elif fault == "missing_decision_id":
                    del event["metadata"]["decision_id"]
                elif fault == "actor":
                    event["actor"] = fixtures.account_id("pricing.author")
                else:
                    # The shipped route copies ``reason`` from ApprovalRecord,
                    # whose field is ``decision_reason``: the event has none.
                    del event["metadata"]["reason"]
            return resp

    receipt, _, _ = fixtures.run(_pending_plan(ApprovalAuditWeb()), scope=_approve_scope())
    _assert_only_journey_fails(receipt, "growth", "audit:price_action")
    detail = receipt["journeys"]["growth"]["first_failure"]["detail"]
    if fault == "native_no_reason":
        assert "carries no reason (owner apps/api/app/routes/priceops.py)" in detail
    elif fault == "missing_decision_id":
        assert "carries no decision_id (owner apps/api/app/routes/priceops.py)" in detail


@pytest.mark.parametrize(
    "target",
    ["self_approved", "approvals_emptied", "record_dropped", "record_other_id",
     "decision_capture", "audit_decision_id", "check_dropped"],
)
def test_resealed_growth_approval_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run(_pending_plan(fixtures.BusinessWeb()), scope=_approve_scope())
    growth = receipt["journeys"]["growth"]
    if target == "self_approved":
        growth["before"]["state"]["created_by"] = APPROVER
        growth["after"]["state"]["created_by"] = APPROVER
    elif target == "approvals_emptied":
        growth["after"]["state"]["approvals"] = []
    elif target == "record_dropped":
        del growth["captured"]["price_approval_record"]
    elif target == "record_other_id":
        growth["captured"]["price_approval_record"]["decision_id"] = "pricing-approval-other"
    elif target == "decision_capture":
        growth["captured"]["price_decision_id"] = "pricing-approval-other"
    elif target == "audit_decision_id":
        next(r for r in growth["audit_refs"] if r["write"] == "price_action")["decision_id"] = "x"
    else:
        growth["checks"] = [
            c for c in growth["checks"] if c["name"] != "read:price_action_separation"
        ]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


# Growth: the computed result, not the plan inputs -----------------------------


def _computed(action: str, web: fixtures.BusinessWeb | None = None) -> tuple[Any, dict[str, Any]]:
    """A plan one step before ``action`` and the scope that authorizes it."""

    web = web or fixtures.BusinessWeb()
    if action == "activate":
        _approved_plan(web)
    else:
        kept = {"simulate": 0, "optimize": 1}[action]
        web.plan["status"] = {"simulate": "candidate", "optimize": "simulated"}[action]
        del web.plan["status_history"][kept:]
        web.plan["optimization"] = None  # not computed yet at this status
    scope = fixtures.scope_document()
    scope["journeys"]["growth"]["writes"]["price_action"] = {
        "action": action, "body": {"reason": "Demand and margin simulation"}
    }
    return web, scope


RESULT_KEYS = {
    action: stored for action, (stored, _) in fixtures.bj.PRICEOPS_RESULTS.items()
}


@pytest.mark.parametrize("action", sorted(RESULT_KEYS))
def test_growth_computed_result_is_kept_and_passes_full_gate(action: str) -> None:
    web, scope = _computed(action)
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_full(receipt)
    growth = receipt["journeys"]["growth"]
    stored = RESULT_KEYS[action]
    assert growth["captured"]["price_action_result"] == growth["after"]["state"][stored]
    assert growth["before"]["state"][stored] is None
    assert growth["after"]["state"]["items"] == growth["before"]["state"]["items"]


@pytest.mark.parametrize(
    "fault", ["missing", "null", "other_version", "other_content", "other_plan", "other_result"]
)
@pytest.mark.parametrize("action", sorted(RESULT_KEYS))
def test_growth_get_must_store_the_replied_result(action: str, fault: str) -> None:
    stored, time_key = fixtures.bj.PRICEOPS_RESULTS[action]

    def change(plan: dict[str, Any]) -> None:
        if fault == "missing":
            del plan[stored]
        elif fault == "null":
            plan[stored] = None
        elif fault == "other_version":
            plan[stored][time_key] = "2026-10-01T00:00:00Z"
        elif fault == "other_content":
            row = plan[stored]["treatments" if action == "activate" else "items"][0]
            row["to_price" if action == "activate" else "downside_gross_margin"] = 1.0
        elif fault == "other_plan":
            plan[stored]["plan_id"] = "PLN-9902"
        else:
            other = "execution" if action != "activate" else "simulation"
            plan[other] = {"plan_id": "PLN-2001"}

    web, scope = _computed(
        action, _OneReplyWeb("GET", PLAN_PATH, change, lambda plan: plan[stored] is not None)
    )
    receipt, _, _ = fixtures.run(web, scope=scope)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")


@pytest.mark.parametrize(
    "action,change",
    [
        # The reply shape the double used to serve: the plan, with no result.
        ("simulate", lambda p: p.pop("expected_gross_margin")),
        ("simulate", lambda p: p.update(items=[{"item_id": "ITEM-1", "store_id": "ST-0412"}])),
        ("simulate", lambda p: p["items"][0].update(store_id="ST-0999")),
        ("simulate", lambda p: p["items"].clear()),
        ("simulate", lambda p: p["items"][0]["demand"].update(p50=None)),
        ("simulate", lambda p: p.update(generated_at="0001-01-01T00:00:00+01:00")),
        ("optimize", lambda p: p.update(solver_version="priceops-heuristic-v1")),
        ("optimize", lambda p: p["solver_metadata"].update(mode="fallback")),
        ("optimize", lambda p: p["solver_metadata"].update(source_snapshot_ids=["snap-999"])),
        ("optimize", lambda p: p.update(is_feasible=False, solver_status="infeasible")),
        ("optimize", lambda p: p.update(hard_constraint_violation_count=1)),
        ("optimize", lambda p: p["items"][0].pop("recommended_price")),
        ("activate", lambda p: p["execution"].update(status="failed")),
        ("activate", lambda p: p["execution"].update(executor="system")),
        ("activate", lambda p: p["execution"].update(correlation_id="other")),
        ("activate", lambda p: p["execution"]["treatments"].clear()),
        ("activate", lambda p: p["execution"]["treatments"][0].update(to_price=99.0)),
    ],
)
def test_growth_reply_without_its_complete_result_stops_before_adlift(
    action: str, change: Any
) -> None:
    web, scope = _computed(action, _OneReplyWeb("POST", f"{PLAN_PATH}/{action}", change))
    receipt, _, _ = fixtures.run(web, scope=scope)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", "write:price_action:result")
    marketer = fixtures.ACTORS["growth"]["marketer"]
    assert not [call for call in web.writes_to("/adlift/") if call[2] == marketer]


def test_growth_activation_moves_the_plan_it_replied_with() -> None:
    web, scope = _computed(
        "activate",
        _OneReplyWeb("POST", f"{PLAN_PATH}/activate", lambda p: p["plan"].update(status="stop")),
    )
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")


@pytest.mark.parametrize(
    "target", ["reply", "reply_dropped", "stored", "stored_dropped", "both_other_time", "check"]
)
@pytest.mark.parametrize("action", sorted(RESULT_KEYS))
def test_resealed_growth_result_tamper_is_blocked(action: str, target: str) -> None:
    web, scope = _computed(action)
    receipt, _, _ = fixtures.run(web, scope=scope)
    growth = receipt["journeys"]["growth"]
    stored, time_key = fixtures.bj.PRICEOPS_RESULTS[action]
    state, captured = growth["after"]["state"], growth["captured"]
    if target == "reply":
        captured["price_action_result"]["plan_id"] = "PLN-9902"
    elif target == "reply_dropped":
        del captured["price_action_result"]
    elif target == "stored":
        state[stored] = {**state[stored], "plan_id": "PLN-9902"}
    elif target == "stored_dropped":
        state[stored] = None
    elif target == "both_other_time":
        state[stored] = {**state[stored], time_key: "2026-10-01T00:00:00Z"}
        captured["price_action_result"] = deepcopy(state[stored])
    else:
        growth["checks"] = [
            row for row in growth["checks"] if row["name"] != "write:price_action:result"
        ]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


HELD_OPTIMIZATION_FAULTS = {
    "other_store": lambda o: o["items"][0].update(store_id="ST-OTHER"),
    "other_plan": lambda o: o.update(plan_id="PLN-9902"),
    "other_solver": lambda o: o.update(solver_version="priceops-heuristic-v1"),
    "other_snapshot": lambda o: o["solver_metadata"].update(source_snapshot_ids=["snap-999"]),
    "other_item": lambda o: o["items"][0].update(item_id="ITEM-9"),
    "row_dropped": lambda o: o["items"].clear(),
    "not_production": lambda o: o["solver_metadata"].update(mode="fallback"),
    "not_safe": lambda o: o.update(is_constraint_safe=1),
    "hidden_price_change": lambda o: o["items"][0].update(price_changed=False),
    "superseded": lambda o: o.update(optimized_at="2026-09-01T00:00:00Z"),
}


def _moving(action: str) -> tuple[Any, dict[str, Any]]:
    """A plan whose held optimization is what ``action`` moves forward."""

    if action == "activate":
        web, scope = _computed(action)
        # The native activate command names its executor; the reason is the service's.
        scope["journeys"]["growth"]["writes"]["price_action"]["body"] = {"executor": APPROVER}
        return web, scope
    if action == "approve":
        return _pending_plan(fixtures.BusinessWeb()), _approve_scope()
    return fixtures.BusinessWeb(), fixtures.scope_document()


@pytest.mark.parametrize("action", ["submit", "approve", "activate"])
def test_growth_moves_the_optimization_of_this_plan(action: str) -> None:
    web, scope = _moving(action)
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_full(receipt)
    state = receipt["journeys"]["growth"]["before"]["state"]
    assert state["optimization"]["items"][0]["store_id"] == state["items"][0]["store_id"]


@pytest.mark.parametrize("fault", [*HELD_OPTIMIZATION_FAULTS, "missing"])
@pytest.mark.parametrize("action", ["submit", "approve", "activate"])
def test_growth_held_optimization_of_another_plan_blocks_before_any_write(
    action: str, fault: str
) -> None:
    web, scope = _moving(action)
    if fault == "missing":
        web.plan["optimization"] = None
    else:
        HELD_OPTIMIZATION_FAULTS[fault](web.plan["optimization"])
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(
        receipt, "growth", "read:price_action_optimization", status="BLOCKED"
    )
    assert receipt["journeys"]["growth"]["requests"]["business_writes"] == 0
    assert receipt["journeys"]["growth"]["requests"]["worker_or_provider_triggers"] == 0
    assert not web.writes_to("/priceops/") and not web.writes_to("/adlift/")


def test_growth_rejection_does_not_need_an_approvable_optimization() -> None:
    web = _pending_plan(fixtures.BusinessWeb())
    web.plan["optimization"].update(is_feasible=False, solver_status="infeasible")
    receipt, _, _ = fixtures.run(web, scope=_approve_scope("rejected"))
    _assert_full(receipt)


@pytest.mark.parametrize("fault", [*HELD_OPTIMIZATION_FAULTS, "missing", "check"])
@pytest.mark.parametrize("action", ["submit", "approve", "activate"])
def test_resealed_growth_held_optimization_tamper_is_blocked(action: str, fault: str) -> None:
    web, scope = _moving(action)
    receipt, _, _ = fixtures.run(web, scope=scope)
    growth = receipt["journeys"]["growth"]
    if fault == "check":
        growth["checks"] = [
            row for row in growth["checks"] if row["name"] != "read:price_action_optimization"
        ]
    for stage in ("before", "after") if fault != "check" else ():
        # Both reads agree, so only the rule itself can refuse the receipt.
        state = growth[stage]["state"]
        if fault == "missing":
            state["optimization"] = None
        else:
            HELD_OPTIMIZATION_FAULTS[fault](state["optimization"])
    if action == "activate" and fault == "other_store":
        for execution in (growth["after"]["state"]["execution"],
                          growth["captured"]["price_action_result"]):
            execution["treatments"][0]["store_id"] = "ST-OTHER"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


def _approval_move(plan: dict[str, Any]) -> dict[str, Any]:
    return next(
        row for row in reversed(plan["status_history"]) if row["to_status"] == "approved_for_pilot"
    )


def _approval_set(key: str, value: Any, **move: Any) -> Any:
    def change(plan: dict[str, Any]) -> None:
        plan["approvals"][-1][key] = value
        _approval_move(plan).update(move)

    return change


AUTHOR = fixtures.account_id("pricing.author")
EARLIER = "2026-09-01T00:00:00Z"

#: One fault per case in an otherwise native, independently approved plan.
HELD_APPROVAL_FAULTS: dict[str, Any] = {
    "missing": lambda p: p["approvals"].clear(),
    "self_approved": _approval_set("actor_id", AUTHOR, actor=AUTHOR),
    "creator_is_approver": lambda p: p.update(created_by=APPROVER),
    "creator_missing": lambda p: p.update(created_by=None),
    "other_plan": _approval_set("plan_id", "PLN-9902"),
    "rejected": _approval_set("decision", "rejected"),
    "other_policy": _approval_set("policy_version", "brand-pricing-policy-v0"),
    "no_decision_id": _approval_set("decision_id", None),
    "expired": _approval_set("approved_at", EARLIER),
    "before_the_optimization": _approval_set("approved_at", EARLIER, occurred_at=EARLIER),
    "move_by_another_actor": lambda p: _approval_move(p).update(actor=AUTHOR),
    "move_for_another_reason": lambda p: _approval_move(p).update(reason="another reason"),
    "move_at_another_time": lambda p: _approval_move(p).update(occurred_at="2026-10-08T07:00:01Z"),
    "move_missing": lambda p: p["status_history"].remove(_approval_move(p)),
    "submission_missing": lambda p: p["status_history"].pop(2),
    "recorded_twice": lambda p: p["approvals"].append(deepcopy(p["approvals"][-1])),
    "unexplained_extra": lambda p: p["approvals"].append(
        {**p["approvals"][-1], "decision_id": "pricing-approval-unexplained"}
    ),
}


def _still_optimized(web: Any) -> None:
    """Review round 17: the approved label alone, its last move still ``optimized``."""

    web.plan["approvals"].clear()
    del web.plan["status_history"][2:]


def _only_the_earlier_round_was_approved(web: Any) -> None:
    fresh = _approved_plan(_second_round(fixtures.BusinessWeb())).plan
    fresh["approvals"].pop()
    web.plan.update(fresh)


def _assert_nothing_was_written(web: Any, receipt: dict[str, Any]) -> None:
    requests = receipt["journeys"]["growth"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0
    assert not web.writes_to("/priceops/") and not web.writes_to("/adlift/")


@pytest.mark.parametrize("rounds", [1, 2])
def test_growth_activation_of_this_rounds_independent_approval_passes(rounds: int) -> None:
    web, scope = _moving("activate")
    if rounds == 2:
        web.plan.update(_approved_plan(_second_round(fixtures.BusinessWeb())).plan)
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_full(receipt)
    state = receipt["journeys"]["growth"]["before"]["state"]
    assert len(state["approvals"]) == rounds
    assert state["approvals"][-1]["actor_id"] == APPROVER != state["created_by"]


@pytest.mark.parametrize("fault", [*HELD_APPROVAL_FAULTS, "still_optimized", "earlier_round"])
def test_growth_activation_without_this_rounds_approval_blocks_before_any_write(
    fault: str,
) -> None:
    web, scope = _moving("activate")
    if fault == "still_optimized":
        _still_optimized(web)
    elif fault == "earlier_round":
        _only_the_earlier_round_was_approved(web)
    else:
        HELD_APPROVAL_FAULTS[fault](web.plan)
    assert web.plan["status"] == "approved_for_pilot"
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(receipt, "growth", "read:price_action_trail", status="BLOCKED")
    _assert_nothing_was_written(web, receipt)


@pytest.mark.parametrize("fault", [*HELD_APPROVAL_FAULTS, "check"])
def test_resealed_growth_activation_without_this_rounds_approval_is_blocked(fault: str) -> None:
    web, scope = _moving("activate")
    receipt, _, _ = fixtures.run(web, scope=scope)
    growth = receipt["journeys"]["growth"]
    if fault == "check":
        growth["checks"] = [
            row for row in growth["checks"] if row["name"] != "read:price_action_trail"
        ]
    else:
        # Both reads agree, so only the rule itself can refuse the receipt.
        for stage in ("before", "after"):
            HELD_APPROVAL_FAULTS[fault](growth[stage]["state"])
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


@pytest.mark.parametrize("fault", ["last_move_missing", "first_move_missing", "skipped_status",
                                   "after_stop", "unattributed"])
@pytest.mark.parametrize("action", ["optimize", "submit", "approve", "activate"])
def test_growth_status_without_the_moves_that_reach_it_blocks_before_any_write(
    action: str, fault: str
) -> None:
    web, scope = _computed(action) if action == "optimize" else _moving(action)
    history = web.plan["status_history"]
    if fault == "last_move_missing":
        history.pop()
    elif fault == "first_move_missing":
        history.pop(0)
    elif fault == "skipped_status":
        history[-1]["from_status"] = "draft"
    elif fault == "after_stop":
        history.insert(0, {**history[0], "to_status": "stop"})
    else:
        history[0]["actor"] = ""
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(receipt, "growth", "read:price_action_trail", status="BLOCKED")
    _assert_nothing_was_written(web, receipt)


@pytest.mark.parametrize("action", ["submit", "approve", "activate"])
def test_growth_moves_must_be_in_time_order(action: str) -> None:
    web, scope = _moving(action)
    web.plan["status_history"][0]["occurred_at"] = "2026-10-08T07:00:01Z"
    receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(receipt, "growth", "read:price_action_trail", status="BLOCKED")
    _assert_nothing_was_written(web, receipt)


@pytest.mark.parametrize("where", ["reply", "stored"])
def test_growth_result_booleans_are_not_numbers(where: str) -> None:
    def change(plan: dict[str, Any]) -> None:
        plan["optimization"]["solver_metadata"]["exploration_enabled"] = 0

    if where == "stored":
        web, scope = _computed(
            "optimize",
            _OneReplyWeb("GET", PLAN_PATH, change, lambda plan: plan["optimization"] is not None),
        )
        receipt, _, _ = fixtures.run(web, scope=scope)
        assert web.changed == 1
        _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")
        return
    web, scope = _computed("optimize")
    receipt, _, _ = fixtures.run(web, scope=scope)
    change({"optimization": receipt["journeys"]["growth"]["captured"]["price_action_result"]})
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


def test_growth_submit_keeps_the_results_the_plan_already_held() -> None:
    web = _OneReplyWeb(
        "GET",
        PLAN_PATH,
        lambda plan: plan.update(optimization={"plan_id": "PLN-2001"}),
        lambda plan: plan["status"] == "pending_approval",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", "readback:price_action_outcome")


def test_growth_result_rules_accept_the_native_service_and_solver_output(tmp_path: Path) -> None:
    from modules.priceops.application.pricing import PriceOpsService
    from modules.priceops.domain.pricing import (
        PRICEOPS_POLICY_VERSION,
        VALID_TRANSITIONS,
        PlanStatus,
        PriceElasticityEstimate,
        PricingPlanItem,
    )
    from modules.priceops.infrastructure.oss_optimizer import (
        PRICEOPS_OSS_SOLVER_VERSION,
        PriceOpsProductionOptimizer,
    )
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurablePriceOpsRepository
    from solver.pricing.constraints import PriceConstraints

    bj = fixtures.bj
    assert bj.PRICEOPS_PRODUCTION_SOLVER_VERSION == PRICEOPS_OSS_SOLVER_VERSION
    assert bj.PRICEOPS_POLICY_VERSION == PRICEOPS_POLICY_VERSION
    for before, after in bj.PRICEOPS_NEXT_STATUS.items():
        assert PlanStatus(after) in VALID_TRANSITIONS[PlanStatus(before)]
    engine = SqliteEngine(tmp_path / "offline-priceops.sqlite3")
    service = PriceOpsService(
        repository=DurablePriceOpsRepository(SqliteDocumentStore(engine)),
        production_optimizer=PriceOpsProductionOptimizer(),
        runtime_mode="production",
    )
    assert service.production_required is True
    service.create_plan(
        tenant_id=fixtures.TENANT,
        plan_id="PLN-2001",
        correlation_id="offline-create",
        created_by=fixtures.account_id("pricing.author"),
        items=[
            PricingPlanItem.create(
                item_id=f"ITEM-{index}", store_id="ST-0412", machine_type="washer_12kg",
                constraints=PriceConstraints(unit_cost=20.0, current_price=50.0),
                baseline_demand=100.0,
                elasticity=PriceElasticityEstimate(elasticity_value=elasticity, confidence=0.9),
                source_snapshot_ids=("snap-201", f"snap-20{index}"),
            )
            for index, elasticity in ((2, -0.4), (3, -0.5))
        ],
    )

    def served() -> dict[str, Any]:
        # The fields of the plan GET route this journey keeps as state.
        repository = service.repository
        payload = repository.get_plan("PLN-2001").to_dict()
        payload["approvals"] = [row.to_dict() for row in repository.list_approvals("PLN-2001")]
        for stored in ("simulation", "optimization", "execution"):
            row = getattr(repository, f"get_{stored}")("PLN-2001")
            payload[stored] = row.to_dict() if row is not None else None
        assert bj.find_surrogate_values(payload) == []
        return json.loads(json.dumps(payload))

    who = {"actor": APPROVER, "reason": "offline"}
    commands = {
        "simulate": lambda: service.simulate("PLN-2001", **who),
        "optimize": lambda: service.optimize("PLN-2001", **who),
        "submit": lambda: service.submit_for_approval("PLN-2001", **who),
        "approve": lambda: service.approve("PLN-2001", actor_id=APPROVER, reason="offline"),
        "activate": lambda: service.activate(
            "PLN-2001", executor=APPROVER, correlation_id="offline-activate"
        ),
    }
    for action, command in commands.items():
        before = served()
        reply = json.loads(json.dumps(command().to_dict()))
        after = served()
        computed = (
            bj.priceops_written_result(action, {**reply, "audit_event_id": "e", "correlation_id": "c"})
            if action in bj.PRICEOPS_RESULTS
            else None
        )
        arguments = {
            "action": action, "plan_id": "PLN-2001", "expected_actor": APPROVER,
            "correlation_id": "offline-activate", "written_result": computed,
        }
        assert bj.priceops_result_valid(before, after, **arguments) is True, action
        assert bj.priceops_held_optimization_ok(
            before, action=action, decision="approved", plan_id="PLN-2001"
        ) is True, action
        assert bj.priceops_trail_ok(before, plan_id="PLN-2001") is True, action
        assert bj.priceops_approvals_valid(
            before, after, action=action, decision="approved", plan_id="PLN-2001",
            expected_actor=APPROVER, expected_reason="offline",
            written_record=reply if action == "approve" else None,
        ) is True, action
        # The replayed old plan state can never stand in for the new one.
        if computed is not None:
            assert bj.priceops_result_valid(before, before, **arguments) is False
    assert after["execution"]["treatments"], "the offline prices must really move"


# One value, or a declared list ---------------------------------------------


@pytest.mark.parametrize(
    "journey_id,method,path,field,check",
    [
        ("growth", "POST", f"{PLAN_PATH}/submit", "correlation_id", "write:price_action"),
        ("growth", "POST", f"{PLAN_PATH}/submit", "plan_id", "write:price_action"),
        ("growth", "POST", f"{PLAN_PATH}/submit", "audit_event_id",
         "write:price_action:capture:price_action_audit_event_id"),
        ("growth", "GET", "/api/v1/adlift/incrementality-jobs/ALJ-77", "job_id",
         "job:business_result"),
        ("expansion", "POST", "/api/v1/netplan/scenarios/NP-SCN-31/submit", "scenario_id",
         "write:submit"),
        ("expansion", "POST", "/api/v1/netplan/scenarios/NP-SCN-31/decide", "approval_id",
         "write:decide:capture:approval_id"),
        ("governance", "POST", "/api/v1/operator/governance/decisions", "correlation_id",
         "write:decision"),
        ("intake", "POST", "/api/v1/operator/network-listings/intake/LI-6001/decide", "id",
         "write:decide"),
    ],
)
@pytest.mark.parametrize("extra", [[], ["unrelated"]], ids=["wrapped", "with_unrelated"])
def test_single_valued_identifiers_never_match_by_list_membership(
    journey_id: str, method: str, path: str, field: str, check: str, extra: list[str]
) -> None:
    web = _OneReplyWeb(
        method, path, lambda payload: payload.update({field: [payload[field], *extra]})
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed
    _assert_only_journey_fails(receipt, journey_id, check)


def test_receipt_keeps_the_served_identifiers_and_job_readback() -> None:
    receipt, _, _ = fixtures.run()
    for journey_id in fixtures.bj.JOURNEY_IDS:
        spec = fixtures.bj.JOURNEYS_BY_ID[journey_id]
        saved = receipt["journeys"][journey_id]["write_readbacks"]
        assert {name: set(row) for name, row in saved.items()} == {
            # The governance export keeps its whole contracted reply instead of dotted bindings.
            step.name: {"package", "export", "correlation_id"}
            if step.name == "export_evidence_package"
            else set(step.response_bindings)
            for step in spec.writes
        }
    growth = receipt["journeys"]["growth"]
    assert growth["write_readbacks"]["price_action"]["correlation_id"] == (
        growth["correlation_ids"]["price_action"]
    )
    assert growth["job_refs"][0]["readback"] == {"job_id": "ALJ-77"}

    # A refused reply is recorded as served, not as expected.
    web = _OneReplyWeb(
        "GET",
        "/api/v1/adlift/incrementality-jobs/ALJ-77",
        lambda payload: payload.update(job_id=["ALJ-77", "ALJ-other"]),
    )
    refused, _, _ = fixtures.run(web, selection=["growth"])
    assert refused["journeys"]["growth"]["job_refs"][0]["readback"] == {
        "job_id": ["ALJ-77", "ALJ-other"]
    }


@pytest.mark.parametrize(
    "target", ["write_list", "write_other", "write_missing", "job_list", "job_missing", "result_other"]
)
def test_resealed_served_identifier_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    growth = receipt["journeys"]["growth"]
    served, ref = growth["write_readbacks"]["price_action"], growth["job_refs"][0]
    if target == "write_list":
        served["correlation_id"] = [served["correlation_id"], "unrelated"]
    elif target == "write_other":
        served["plan_id"] = "PLN-9902"
    elif target == "write_missing":
        del growth["write_readbacks"]["adlift_job"]
    elif target == "job_list":
        ref["readback"]["job_id"] = ["ALJ-77", "ALJ-other"]
    elif target == "job_missing":
        del ref["readback"]
    else:
        ref["result_readback"]["report_id"] = "ALR-76"
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


@pytest.mark.parametrize(
    "path,served,ok",
    [
        ("approvals[approval_id=A].modelled_constraint_classes", ["CAPITAL", "OPEX"], True),
        ("store.netPlanScenarios[id=A].modelledConstraintClasses", ["CAPITAL", "CAPITAL"], False),
        ("store.netPlanScenarios[id=A].modelledConstraintClasses", ["CAPITAL", 1], False),
        ("store.netPlanScenarios[id=A].modelledConstraintClasses", "CAPITAL", False),
        ("correlation_id", "CAPITAL", True),
        ("correlation_id", ["CAPITAL"], False),
        ("correlation_id", {"CAPITAL": 1}, False),
    ],
)
def test_binding_arity_is_decided_by_the_declared_field(path: str, served: Any, ok: bool) -> None:
    assert fixtures.bj._binding_matches(path, served, "CAPITAL") is ok


# Expansion: both store fields, scenario, disclosure and approval -----------

SOLVE_PATH = "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
DECIDE_PATH = "/api/v1/netplan/scenarios/NP-SCN-31/decide"


@pytest.mark.parametrize(
    "fault,check",
    [
        ("storeId", "write:solve"),
        ("storeId_missing", "write:solve"),
        ("id", "write:solve"),
        ("scenario_link", "write:solve:projection_validity"),
        ("disclosure_alias", "write:solve:projection_validity"),
        ("duplicate_row", "write:solve"),
    ],
)
def test_expansion_solve_reply_for_another_store_or_scenario_stops_before_ui(
    fault: str, check: str
) -> None:
    def change(payload: dict[str, Any]) -> None:
        store = payload["store"]
        if fault == "storeId_missing":
            del store["storeId"]
        elif fault in {"storeId", "id"}:
            store[fault] = "RB-OTHER"
        elif fault == "scenario_link":
            store["canonicalNetPlanScenarioIds"] = ["NP-OTHER"]
        elif fault == "disclosure_alias":
            store["netPlanScenarios"][0]["modelled_constraint_classes"] = ["OTHER"]
        else:
            store["netPlanScenarios"].append(deepcopy(store["netPlanScenarios"][0]))

    web, ui = _OneReplyWeb("POST", SOLVE_PATH, change), fixtures.OfflineUi()
    receipt, _, _ = fixtures.run(web, ui=ui)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", check)
    assert ui.calls == []
    assert not web.writes_to("/api/v1/netplan/")


def test_expansion_initial_projection_with_other_store_id_blocks_before_any_write() -> None:
    web = fixtures.BusinessWeb()
    web.rebalance["storeId"] = "RB-OTHER"
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(
        receipt, "expansion", "read:read_rebalance_projection", status="BLOCKED"
    )
    assert receipt["journeys"]["expansion"]["requests"]["business_writes"] == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("authentic_approval_verified", False),
        ("modelled_constraint_classes", ["OTHER"]),
        ("modelled_constraint_classes", ["CAPITAL", "OTHER"]),
        ("unmodelled_constraint_classes", ["OTHER"]),
        ("approval_principal_id", fixtures.account_id("someone.else")),
        ("approval_receipt_id", "EXP-APPROVAL-OTHER"),
        ("solver_problem_hash", "0" * 64),
        ("disclosure_acknowledgement_id", "ACK-OTHER"),
        ("decided_at", "0001-01-01T00:00:00+01:00"),
    ],
)
def test_expansion_decide_reply_must_be_the_verified_approval(field: str, value: Any) -> None:
    web = _OneReplyWeb("POST", DECIDE_PATH, lambda payload: payload.update({field: value}))
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:decide:approval_record")


@pytest.mark.parametrize("where", ["POST", "GET"])
def test_expansion_decide_reply_and_get_must_be_one_record(where: str) -> None:
    # A native field outside the disclosure contract still may not differ.
    if where == "POST":
        web = _OneReplyWeb("POST", DECIDE_PATH, lambda p: p.update(approved_by="someone.else"))
    else:
        web = _OneReplyWeb(
            "GET",
            "/api/v1/netplan/scenarios/NP-SCN-31",
            lambda p: p["approvals"][-1].update(approved_by="someone.else"),
            lambda p: p["status"] == "approved",
        )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "readback:written_record_identity")


@pytest.mark.parametrize(
    "target", ["store_id", "record_dropped", "record_authentic", "record_classes", "record_both_classes"]
)
def test_resealed_expansion_store_or_approval_record_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    record = expansion["captured"]["decide_approval_record"]
    if target == "store_id":
        expansion["write_readbacks"]["solve"]["store.storeId"] = "RB-OTHER"
    elif target == "record_dropped":
        del expansion["captured"]["decide_approval_record"]
    elif target == "record_authentic":
        record["authentic_approval_verified"] = False
    else:
        record["modelled_constraint_classes"] = ["CAPITAL", "OTHER"]
        if target == "record_both_classes":
            expansion["after"]["state"]["approvals"][-1]["modelled_constraint_classes"] = [
                "CAPITAL", "OTHER"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    _assert_gate_refuses(receipt, "expansion")


SCENARIO_PATH = "/api/v1/netplan/scenarios/NP-SCN-31"


class _ApproverReadWeb(fixtures.BusinessWeb):
    """Change only what the approver itself is served for the scenario."""

    def __init__(self, stage: str, change: Any) -> None:
        super().__init__()
        self.stage, self.change, self.changed = stage, change, 0

    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        resp = deepcopy(super().request(method, path, **kwargs))
        if (
            method == "GET"
            and path == SCENARIO_PATH
            and self.calls[-1][2] == fixtures.ACTORS["expansion"]["approver"]
            and (resp.payload["status"] == "approved") is (self.stage == "readback")
        ):
            self.changed += 1
            return self.change(resp) or resp
        return resp


def test_expansion_approver_reads_back_the_approval_it_wrote() -> None:
    web = fixtures.BusinessWeb()
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    planner, approver = (fixtures.ACTORS["expansion"][slot] for slot in ("primary", "approver"))
    calls = [(call[0], call[2]) for call in web.calls if call[1] in {SCENARIO_PATH, DECIDE_PATH}]
    assert calls[-3:] == [("POST", approver), ("GET", planner), ("GET", approver)]
    expansion = receipt["journeys"]["expansion"]
    captured = expansion["captured"]
    for stage, identity in (("read", "before"), ("readback", "after")):
        assert captured[f"approver_{stage}"]["identity"] == expansion[identity]
        assert captured[f"approver_{stage}"]["tenant_id"] == fixtures.TENANT
    decision = captured["approver_readback"]["served_decision"]
    assert decision["account_ref"] == fixtures.account_id(approver)
    assert decision["correlation_id"] == captured["approver_readback"]["correlation_id"]


@pytest.mark.parametrize(
    "change,check",
    [
        (lambda r: r.payload.update(tenant_id=fixtures.FOREIGN_TENANT), "tenant_binding"),
        (lambda r: r.payload.pop("tenant_id") and None, "tenant_binding"),
        (lambda r: r.payload.update(scenario_id="NP-SCN-99"), "record_binding"),
        (lambda r: r.payload.update(model_version="sitescore-old"), "same_record"),
    ],
)
def test_expansion_approver_first_read_of_another_record_blocks_before_any_write(
    change: Any, check: str
) -> None:
    web = _ApproverReadWeb("read", change)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(
        receipt, "expansion", f"read:approver_read_scenario:{check}", status="BLOCKED"
    )
    assert receipt["journeys"]["expansion"]["requests"]["business_writes"] == 0
    assert not web.writes_to("/netplan/")


@pytest.mark.parametrize(
    "change,check",
    [
        (lambda r: fixtures.Resp(403, {"error": {"code": "FORBIDDEN"}}), ""),
        (lambda r: fixtures.Resp(404, {}), ""),
        (lambda r: r.payload["approvals"].clear(), ":same_record"),
        (lambda r: r.payload["approvals"][-1].update(reason="another reason"), ":same_record"),
        (lambda r: r.payload.update(tenant_id=fixtures.FOREIGN_TENANT), ":tenant_binding"),
        (lambda r: r.payload.update(scenario_id="NP-SCN-99"), ":record_binding"),
    ],
)
def test_expansion_approver_must_read_back_this_approval(change: Any, check: str) -> None:
    web = _ApproverReadWeb("readback", change)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(
        receipt, "expansion", f"readback:approver_readback_scenario{check}"
    )


def test_expansion_approver_readback_without_its_served_decision_fails() -> None:
    class NoDecisionWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == SCENARIO_PATH
                and self.scenario["status"] == "approved"
                and self.calls[-1][2] == fixtures.ACTORS["expansion"]["approver"]
            ):
                self.audit.pop()
            return resp

    receipt, _, _ = fixtures.run(NoDecisionWeb())
    _assert_only_journey_fails(receipt, "expansion", "readback:approver_served_decision")


@pytest.mark.parametrize("stage", ["read", "readback"])
@pytest.mark.parametrize(
    "target", ["dropped", "tenant", "state", "correlation", "account", "check", "not_an_object"]
)
def test_resealed_expansion_approver_view_tamper_is_blocked(stage: str, target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    captured = expansion["captured"]
    view = captured[f"approver_{stage}"]
    if target == "dropped":
        del captured[f"approver_{stage}"]
    elif target == "tenant":
        view["tenant_id"] = fixtures.FOREIGN_TENANT
    elif target == "state":
        view["identity"] = {**view["identity"], "record_id": "NP-SCN-99"}
    elif target == "correlation":
        view["correlation_id"] = ["x"]
    elif target == "account":
        decision = (
            expansion["actor"]["verified_grants"]["approver"]
            if stage == "read"
            else view["served_decision"]
        )
        decision["account_ref"] = expansion["scope"]["account_ids"]["primary"]
    elif target == "check":
        name = "read_scenario" if stage == "read" else "readback_scenario"
        expansion["checks"] = [
            row for row in expansion["checks"]
            if row["name"] != f"{stage}:approver_{name}:tenant_binding"
        ]
    else:
        captured[f"approver_{stage}"] = ["x"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    _assert_gate_refuses(receipt, "expansion")


@pytest.mark.parametrize("value", [1, 1.0, "true"])
@pytest.mark.parametrize("stage,holder", [
    ("read", "approval_disclosure_readiness"), ("readback", "approvals"),
])
def test_expansion_approver_view_booleans_are_strict(stage: str, holder: str, value: Any) -> None:
    def change(resp: fixtures.Resp) -> None:
        if holder == "approvals":
            resp.payload["approvals"][-1].update(authentic_approval_verified=value)
        else:
            resp.payload[holder].update(ready=value)

    web = _ApproverReadWeb(stage, change)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    name = "read_scenario" if stage == "read" else "readback_scenario"
    _assert_only_journey_fails(
        receipt, "expansion", f"{stage}:approver_{name}:same_record",
        status="BLOCKED" if stage == "read" else "FAILED",
    )


@pytest.mark.parametrize("views", [("approver",), ("primary",), ("approver", "primary")])
def test_resealed_expansion_approval_booleans_are_strict(views: tuple[str, ...]) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    held = {
        "approver": expansion["captured"]["approver_readback"]["identity"],
        "primary": expansion["after"],
    }
    for view in views:
        held[view] = deepcopy(held[view])
        held[view]["state"]["approvals"][-1]["authentic_approval_verified"] = 1
    expansion["captured"]["approver_readback"]["identity"] = held["approver"]
    expansion["after"] = held["primary"]
    if "primary" in views:
        expansion["captured"]["decide_approval_record"]["authentic_approval_verified"] = 1
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    _assert_gate_refuses(receipt, "expansion")


@pytest.mark.parametrize("source", ["approver", "primary"])
def test_expansion_approver_readback_needs_its_own_decision_event(source: str) -> None:
    class ReplayedEventWeb(fixtures.BusinessWeb):
        """Serve an earlier decision's event id again for the approver's readback."""

        replayed = 0

        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and path == SCENARIO_PATH
                and self.scenario["status"] == "approved"
                and self.calls[-1][2] == fixtures.ACTORS["expansion"]["approver"]
            ):
                account = fixtures.account_id(fixtures.ACTORS["expansion"][source])
                first = next(
                    row for row in self.audit
                    if row["event_type"] == fixtures.bj.SECURITY_EVENT_TYPE
                    and row["actor"] == account
                )
                self.audit[-1]["event_id"] = first["event_id"]
                self.replayed += 1
            return resp

    web = ReplayedEventWeb()
    receipt, _, _ = fixtures.run(web)
    assert web.replayed == 1
    _assert_only_journey_fails(receipt, "expansion", "readback:approver_served_decision")


@pytest.mark.parametrize(
    "target", ["before_grant", "before_event", "before_correlation", "primary_event", "own_write"]
)
def test_resealed_expansion_approver_readback_is_a_separate_read(target: str) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    grants = expansion["actor"]["verified_grants"]
    view = expansion["captured"]["approver_readback"]
    decision = view["served_decision"]
    grant = grants["approver"]
    assert decision["event_id"] != grant["event_id"]
    assert view["correlation_id"] != grant["correlation_id"]
    if target == "before_grant":
        view.update(correlation_id=grant["correlation_id"], served_decision=grant.copy())
    elif target == "before_event":
        decision["event_id"] = grant["event_id"]
    elif target == "primary_event":
        decision["event_id"] = grants["primary"]["event_id"]
    else:
        correlation = (
            grant["correlation_id"]
            if target == "before_correlation"
            else expansion["correlation_ids"]["decide"]
        )
        view["correlation_id"] = decision["correlation_id"] = correlation
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    _assert_gate_refuses(receipt, "expansion")


# One audit event proves one request ------------------------------------------

SUBMIT_PATH = "/api/v1/netplan/scenarios/NP-SCN-31/submit"


class _ReplayedEventWeb(fixtures.BusinessWeb):
    """Serve one new audit event under the id of an earlier one, once."""

    def __init__(self, earlier: tuple[str, str], later: tuple[str, str], when: Any = None) -> None:
        super().__init__()
        self.earlier, self.later = earlier, later
        self.when = when or (lambda web: True)
        self.replayed = 0

    def _named(self, event: dict[str, Any]) -> tuple[str, str]:
        """An authorization names no URL, so tell it by the request it was recorded for."""
        return event["event_type"], self.authorized_paths.get(
            event["event_id"], event["resource"]
        )

    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        start = len(self.audit)
        resp = super().request(method, path, **kwargs)
        for event in self.audit[start:]:
            if (
                self.replayed
                or self._named(event) != self.later
                or not self.when(self)
            ):
                continue
            first = next(
                row for row in self.audit[:start]
                if self._named(row) == self.earlier
            )
            # The reply of the write names the same event the log serves.
            resp = fixtures.Resp(
                resp.status,
                json.loads(json.dumps(resp.payload).replace(event["event_id"], first["event_id"])),
                **({"cookies": resp.cookies} if getattr(resp, "cookies", None) else {}),
            )
            event["event_id"] = first["event_id"]
            self.replayed += 1
        return resp


AUTHZ = fixtures.bj.SECURITY_EVENT_TYPE


def _approver_readback(web: fixtures.BusinessWeb) -> bool:
    return (
        web.scenario["status"] == "approved"
        and web.calls[-1][2] == fixtures.ACTORS["expansion"]["approver"]
    )


@pytest.mark.parametrize(
    "journey_id,earlier,later,when",
    [
        # Review round 17: the approver's final GET replays the decide POST.
        ("expansion", (AUTHZ, DECIDE_PATH), (AUTHZ, SCENARIO_PATH), _approver_readback),
        ("expansion", (AUTHZ, SOLVE_PATH), (AUTHZ, SUBMIT_PATH), None),
        ("expansion", (AUTHZ, SUBMIT_PATH), (AUTHZ, DECIDE_PATH), None),
        (
            "expansion",
            ("rebalance.netplan.solved", "operator/network-rebalance/stores/RB-801"),
            ("netplan.submitted", "netplan/scenarios/NP-SCN-31/submit"),
            None,
        ),
        # No approver here: the same rule covers every journey's reads and writes.
        ("growth", (AUTHZ, PLAN_PATH), (AUTHZ, f"{PLAN_PATH}/submit"), None),
        # One platform log serves all six journeys.
        ("expansion", (AUTHZ, f"{PLAN_PATH}/submit"), (AUTHZ, DECIDE_PATH), None),
    ],
    ids=["decide_then_readback", "solve_then_submit", "submit_then_decide", "business_event",
         "growth_read_then_write", "another_journey"],
)
def test_one_audit_event_never_proves_two_requests(
    journey_id: str, earlier: tuple[str, str], later: tuple[str, str], when: Any
) -> None:
    web = _ReplayedEventWeb(earlier, later, when)
    receipt, _, _ = fixtures.run(web)
    assert web.replayed == 1
    _assert_only_journey_fails(receipt, journey_id, "audit:distinct_requests")


def _approver_grant_read(web: fixtures.BusinessWeb) -> bool:
    return (
        web.scenario["status"] != "approved"
        and web.calls[-1][2] == fixtures.ACTORS["expansion"]["approver"]
    )


@pytest.mark.parametrize(
    "journey_id,earlier,later,when",
    [
        # Review round 18: the approver's grant read is served the primary's event.
        ("expansion", (AUTHZ, SCENARIO_PATH), (AUTHZ, SCENARIO_PATH), _approver_grant_read),
        # The grant read is served an event an earlier journey already rests on.
        ("expansion", (AUTHZ, f"{PLAN_PATH}/submit"), (AUTHZ, SCENARIO_PATH), None),
    ],
    ids=["approver_replays_primary", "primary_replays_another_journey"],
)
def test_replayed_grant_event_blocks_before_writes_are_armed(
    journey_id: str, earlier: tuple[str, str], later: tuple[str, str], when: Any
) -> None:
    web = _ReplayedEventWeb(earlier, later, when)
    receipt, _, _ = fixtures.run(web)
    assert web.replayed == 1
    entry = receipt["journeys"][journey_id]
    grants = entry["actor"]["verified_grants"]
    assert len({grant["correlation_id"] for grant in grants.values()}) == len(grants) == 2
    if when is _approver_grant_read:
        assert grants["primary"]["event_id"] == grants["approver"]["event_id"]
    assert entry["preflight_passed"] is False
    assert entry["requests"]["business_writes"] == 0
    assert entry["requests"]["worker_or_provider_triggers"] == 0
    assert not [call for call in web.calls if call[0] == "POST" and "netplan" in call[1]]
    assert web.scenario["status"] != "approved"
    _assert_only_journey_fails(receipt, journey_id, "grant:distinct_evidence", status="BLOCKED")


def test_distinct_grant_events_arm_the_writes() -> None:
    web = fixtures.BusinessWeb()
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    for entry in receipt["journeys"].values():
        assert entry["preflight_passed"] is True
        grants = entry["actor"]["verified_grants"].values()
        assert len({grant["event_id"] for grant in grants}) == len(grants)
        assert {"grant:distinct_evidence"} <= {c["name"] for c in entry["checks"] if c["ok"]}


# The receipt keeps the release each party actually reported -------------------

#: The same SHA, built into other API and Web images.
OTHER_IMAGES = fixtures.manifest(
    images={"api": f"oday-api@sha256:{'3' * 64}", "web": f"oday-web@sha256:{'4' * 64}"}
)
OTHER_DIGEST = OTHER_IMAGES["manifest_digest"]


def _assert_release_refused(receipt: dict[str, Any], digest: str, checks: set[str]) -> None:
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt, expected_digest=digest) == checks
    report = fixtures.gate_report(receipt, expected_manifest_digest=digest)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_receipt_resealed_for_other_images_of_the_same_sha_is_blocked() -> None:
    # Review round 18: only the top-level digest names the other images.
    assert OTHER_IMAGES["candidate_sha"] == fixtures.SHA and OTHER_DIGEST != fixtures.DIGEST
    receipt, _, _ = fixtures.run()
    receipt["release"]["manifest_digest"] = OTHER_DIGEST
    _assert_release_refused(receipt, OTHER_DIGEST, {"business_journeys:manifest_digest"})


def test_environment_supplied_digest_and_plain_reseal_still_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(fixtures.bj.MANIFEST_DIGEST_ENV, fixtures.DIGEST)
    digest = fixtures.bj.parse_args([]).expected_manifest_digest
    receipt, _, api = fixtures.run(expected_digest=digest)
    assert not [part for part in receipt["command"]["argv"] if "digest" in part]
    # One anonymous API read, as before: the receipt only keeps its answer.
    assert api.calls == [f"GET {fixtures.bj.RELEASE_IDENTITY_PATH}"]
    fixtures.reseal(receipt)
    _assert_full(receipt)


def test_release_identity_evidence_keeps_only_release_fields() -> None:
    web = fixtures.BusinessWeb()
    web.release_identity["debug"] = "not release evidence"
    receipt, _, _ = fixtures.run(web)
    api = {
        "release_sha": fixtures.SHA, "release_profile": "full",
        "release_profile_valid": True, "manifest_digest": fixtures.DIGEST,
    }
    assert receipt["release"]["api_identity"] == api
    for entry in receipt["journeys"].values():
        assert entry["release_identity"] == {
            **api, "web_release_sha": fixtures.SHA, "web_release_profile": "full",
            "web_manifest_digest": fixtures.DIGEST,
        }
    assert receipt["scope_authorization"]["release_sha"] == fixtures.SHA
    assert receipt["scope_authorization"]["manifest_digest"] == fixtures.DIGEST


_SERVED = {
    "scope": lambda receipt: receipt["scope_authorization"],
    "api": lambda receipt: receipt["release"]["api_identity"],
    "bff": lambda receipt: receipt["journeys"]["intake"]["release_identity"],
}
_CHECK_OF = {
    "release_sha": "business_journeys:release_sha",
    "manifest_digest": "business_journeys:manifest_digest",
    "release_profile": "business_journeys:sealed_profile",
    "release_profile_valid": "business_journeys:sealed_profile",
}
_WRONG = {
    "release_sha": "c" * 40, "manifest_digest": OTHER_DIGEST,
    "release_profile": "dev-admin", "release_profile_valid": False,
}


@pytest.mark.parametrize("fault", ["missing", "null", "wrong"])
@pytest.mark.parametrize(
    "source,key",
    [
        *(("scope", key) for key in ("release_sha", "manifest_digest")),
        *(("api", key) for key in _CHECK_OF),
        *(("bff", key) for key in _CHECK_OF),
        *(("bff", f"web_{key}") for key in ("release_sha", "manifest_digest", "release_profile")),
    ],
)
def test_resealed_release_identity_must_name_this_release(
    source: str, key: str, fault: str
) -> None:
    receipt, _, _ = fixtures.run()
    served = _SERVED[source](receipt)
    name = key.removeprefix("web_")
    if fault == "missing":
        served.pop(key)
    else:
        served[key] = None if fault == "null" else _WRONG[name]
    _assert_release_refused(receipt, fixtures.DIGEST, {_CHECK_OF[name]})


@pytest.mark.parametrize("source", ["api", "bff"])
@pytest.mark.parametrize("value", [None, [], "full", {}])
def test_receipt_without_a_served_release_identity_is_blocked(source: str, value: Any) -> None:
    receipt, _, _ = fixtures.run()
    holder, key = (
        (receipt["release"], "api_identity") if source == "api"
        else (receipt["journeys"]["operations"], "release_identity")
    )
    holder[key] = value
    _assert_release_refused(receipt, fixtures.DIGEST, set(_CHECK_OF.values()))
    holder.pop(key)
    _assert_release_refused(receipt, fixtures.DIGEST, set(_CHECK_OF.values()))


def _refs(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["write"]: row for row in entry["audit_refs"]}


@pytest.mark.parametrize(
    "journey_id,target",
    [
        ("expansion", "readback_is_decide"),
        ("expansion", "solve_submit_authorization"),
        ("expansion", "solve_submit_event"),
        ("expansion", "padded_event"),
        ("expansion", "event_is_other_authorization"),
        ("expansion", "read_correlation_is_write"),
        ("growth", "grant_is_grant"),
        ("growth", "grant_is_write"),
        ("growth", "grant_correlations"),
        ("intake", "policy_authorization"),
        ("intake", "policy_native_correlation"),
        ("operations", "check"),
        ("franchise", "ref_repeated"),
        ("franchise", "ref_unexplained"),
        ("franchise", "ref_not_an_object"),
    ],
)
def test_resealed_receipt_reusing_audit_evidence_is_blocked(journey_id: str, target: str) -> None:
    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"][journey_id]
    refs, grants = _refs(entry), entry["actor"]["verified_grants"]
    if target == "readback_is_decide":
        entry["captured"]["approver_readback"]["served_decision"]["event_id"] = refs["decide"][
            "authorization_event_id"
        ]
    elif target == "solve_submit_authorization":
        refs["solve"]["authorization_event_id"] = refs["submit"]["authorization_event_id"]
    elif target == "solve_submit_event":
        refs["solve"]["event_id"] = refs["submit"]["event_id"]
    elif target == "padded_event":
        refs["solve"]["event_id"] = f" {refs['submit']['event_id']} "
    elif target == "event_is_other_authorization":
        refs["solve"]["event_id"] = refs["submit"]["authorization_event_id"]
    elif target == "read_correlation_is_write":
        grants["primary"]["correlation_id"] = entry["correlation_ids"]["solve"]
    elif target == "grant_is_grant":
        grants["marketer"]["event_id"] = grants["primary"]["event_id"]
    elif target == "grant_is_write":
        grants["primary"]["event_id"] = refs["price_action"]["authorization_event_id"]
    elif target == "grant_correlations":
        grants["marketer"]["correlation_id"] = grants["primary"]["correlation_id"]
    elif target == "policy_authorization":
        policy = next(ref for write, ref in refs.items() if write != "decide")
        policy["authorization_event_id"] = refs["decide"]["authorization_event_id"]
    elif target == "policy_native_correlation":
        grants["primary"]["correlation_id"] = entry["policy_outcome"]["submission"]["correlation_id"]
    elif target == "check":
        entry["checks"] = [
            row for row in entry["checks"] if row["name"] != "audit:distinct_requests"
        ]
    elif target == "ref_repeated":
        entry["audit_refs"].append({**refs["report"], "event_id": "evt-other",
                                    "authorization_event_id": "authz-other"})
    elif target == "ref_unexplained":
        entry["audit_refs"].append({"write": "another_write", "source": "platform",
                                    "event_id": "evt-other",
                                    "authorization_event_id": "authz-other"})
    else:
        entry["audit_refs"].append("evt-other")
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    _assert_gate_refuses(receipt, journey_id)


@pytest.mark.parametrize("target", ["authorization", "event", "grant", "correlation"])
def test_resealed_receipt_reusing_another_journeys_evidence_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run()
    order = fixtures.bj.JOURNEY_IDS
    first, later = sorted(("growth", "expansion"), key=order.index)
    entries = {key: receipt["journeys"][key] for key in (first, later)}
    growth, solve = _refs(entries["growth"])["adlift_job"], _refs(entries["expansion"])["solve"]
    grants = {key: entries[key]["actor"]["verified_grants"]["primary"] for key in entries}
    if target == "authorization":
        solve["authorization_event_id"] = growth["authorization_event_id"]
    elif target == "event":
        solve["event_id"] = growth["event_id"]
    elif target == "grant":
        grants["expansion"]["event_id"] = grants["growth"]["event_id"]
    else:
        grants["expansion"]["correlation_id"] = grants["growth"]["correlation_id"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{later}"}
    _assert_gate_refuses(receipt, later)


# Intake: source, policy, native trail and snapshot evidence -----------------

INTAKE_PATH = "/api/v1/operator/network-listings/intake/LI-6001"
LISTINGS_PATH = "/api/v1/operator/network-listings"


def _intake_scope(action: str) -> dict[str, Any]:
    scope = fixtures.scope_document()
    intake = scope["journeys"]["intake"]
    intake["writes"]["decide"]["action"] = action
    intake["writes"]["decide"]["body"]["action"] = action
    if action in {"revise", "duplicate"}:
        intake["records"]["target_listing_id"] = "L-2024"
        intake["writes"]["decide"]["body"]["targetListingId"] = "L-2024"
    return scope


@pytest.mark.parametrize(
    "field,value",
    [
        ("policy", "SOURCE_BLOCKED"),
        # Also admissible on the first read, but not the policy this intake had.
        ("policy", "APPROVED_RETRIEVAL"),
        ("sourceId", "other-source"),
        ("intakeMethod", "URL"),
        ("snapshotId", "snap-other"),
    ],
)
@pytest.mark.parametrize("stage", ["POST", "GET"])
def test_intake_decision_must_keep_source_and_policy(stage: str, field: str, value: str) -> None:
    web = _OneReplyWeb(
        stage,
        f"{INTAKE_PATH}/decide" if stage == "POST" else INTAKE_PATH,
        lambda payload: payload.update({field: value}),
        lambda payload: payload["version"] == 4,
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(
        receipt,
        "intake",
        "write:decide"
        if stage == "POST" and field != "snapshotId"
        else "readback:intake_decision_outcome",
    )


def test_native_quarantine_trail_constants_are_the_shipped_writers() -> None:
    import inspect

    from modules.listing.application import (
        native_intake_identity,
        native_intake_source_policy,
        native_intake_start,
    )
    from shared.infrastructure.persistence import canonical_intakes_sql

    modules = (
        canonical_intakes_sql,
        native_intake_start,
        native_intake_identity,
        native_intake_source_policy,
    )
    principals = (
        None,
        native_intake_start.NATIVE_INTAKE_START_JOB_TYPE,
        native_intake_identity.NATIVE_INTAKE_IDENTITY_JOB_TYPE,
        native_intake_source_policy.NATIVE_INTAKE_SOURCE_POLICY_JOB_TYPE,
    )
    trail = fixtures.bj.NATIVE_POLICY_QUARANTINE_TRAIL
    assert tuple(row[2] for row in trail) == principals
    for module, row in zip(modules, trail, strict=True):
        assert row[3] in inspect.getsource(module)


@pytest.mark.parametrize(
    "index,field,value",
    [
        (0, "permission", "intake.quarantine"),
        (0, "expected_version", 1),
        (1, "service_principal", "native-intake-source-policy"),
        (1, "permission", "intake.create"),
        (1, "job_id", None),
        (1, "source_policy_version", 7),
        (2, "service_principal", "native-intake-start"),
        (2, "permission", "identity.resolve"),
        (2, "source_policy_version", None),
        (3, "service_principal", "native-intake-identity"),
        (3, "permission", "intake.process"),
        (3, "expected_version", 99),
        (3, "expected_version", None),
        (3, "expected_version", True),
        (3, "actor_subject_id", fixtures.account_id(fixtures.ACTORS["intake"]["primary"])),
    ],
)
@pytest.mark.parametrize("resealed", [False, True], ids=["served", "resealed"])
def test_intake_policy_trail_is_checked_step_by_step(
    index: int, field: str, value: Any, resealed: bool
) -> None:
    web = fixtures.BusinessWeb()
    if not resealed:
        web.policy_intake["processing_history"]["items"][index][field] = value
        receipt, _, _ = fixtures.run(web)
        _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
        return
    receipt, _, _ = fixtures.run(web)
    receipt["journeys"]["intake"]["policy_outcome"]["transitions"][index][field] = value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    _assert_gate_refuses(receipt, "intake")


@pytest.mark.parametrize("action", ["revise", "duplicate"])
def test_intake_revision_is_proven_by_the_native_snapshot_evidence(action: str) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    _assert_full(receipt)
    captured = receipt["journeys"]["intake"]["captured"]
    assert captured["intake_target_before"]["sourceEvidence"] == ["snap-0"]
    assert captured["intake_target_after"]["sourceEvidence"] == ["snap-0", "snap-1"]


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize("fault", ["fixture_marker", "not_added", "prior_lost", "status", "source", "facts"])
def test_intake_revision_without_native_snapshot_evidence_is_refused(
    action: str, fault: str
) -> None:
    def change(payload: dict[str, Any]) -> None:
        target = next(row for row in payload["listings"] if row["id"] == "L-2024")
        if fault == "fixture_marker":
            target["sourceEvidence"] = ["snap-0", "EV-LI-6001-REVISION", "EV-LI-6001-DUPLICATE"]
        elif fault == "not_added":
            target["sourceEvidence"] = ["snap-0"]
        elif fault == "prior_lost":
            target["sourceEvidence"] = ["snap-1"]
        elif fault == "status":
            target["status"] = "new"
        elif fault == "source":
            target["sourceId"] = "other-source"
        else:
            target["rentPerMonth"] = 1.0

    web = _OneReplyWeb(
        "GET",
        LISTINGS_PATH,
        change,
        lambda payload: any("snap-1" in row["sourceEvidence"] for row in payload["listings"]),
    )
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", "readback:intake_decision_outcome")


@pytest.mark.parametrize("snapshot", [None, "", "snap-0"])
def test_intake_revision_without_attributable_snapshot_blocks_before_writes(snapshot: Any) -> None:
    web = fixtures.BusinessWeb()
    web.intake["snapshotId"] = snapshot
    receipt, _, _ = fixtures.run(web, scope=_intake_scope("revise"))
    _assert_only_journey_fails(
        receipt, "intake", "read:target_snapshot_evidence", status="BLOCKED"
    )
    assert not web.writes_to("/network-listings/") and not web.writes_to("/canonical-intakes")


def _native_decision(
    path: Any, action: str, held: str, snapshot: str | None, *,
    url: str | None = "https://broker.example.invalid/B", cells: dict[str, Any] | None = None,
    lost: tuple[str, ...] = (),
) -> dict[str, Any]:
    """One real ``decide_intake`` through its durable repository, as HTTP serves it.

    ``held`` names the match before the decision: the durable listing this
    decision may target ("same"), another listing ("other") or no match ("none").
    ``cells`` replaces submitted fields; ``...`` leaves one out. ``lost`` names
    what the stored intake itself does not have.
    """

    from modules.listing.application.intake_authorization import (
        authorize_intake_action,
        mask_intake,
        mask_listing,
    )
    from modules.opsboard.application.network_listings import NetworkListingService
    from shared.auth import Principal, Role, Scope
    from shared.infrastructure.persistence.factory import _durable_bundle

    bundle = _durable_bundle(path / "offline-intake.sqlite3")
    principal = Principal(
        fixtures.account_id("intake.manager"), frozenset({Role.SITE_REVIEWER}),
        Scope(tenant_id=fixtures.TENANT),
    )
    service = NetworkListingService(
        bundle.listing_repository, bundle.operator_intake_repository,
        seed_fixtures=False, tenant_id=fixtures.TENANT,
    )

    def listings() -> dict[str, dict[str, Any]]:
        rows = service.snapshot(tenant_id=fixtures.TENANT)["listings"]
        return {row["id"]: mask_listing(principal, deepcopy(row)) for row in rows}

    def decide(intake_id: str, action: str, rent: str, snapshot: str | None, match: Any,
               target: str | None = None, url: str | None = "https://broker.example.invalid/A",
               cells: dict[str, Any] | None = None,
               lost: tuple[str, ...] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
        fields = {
            "address": {"normalizedValue": "Manual address 1"},
            "providerListingId": {"normalizedValue": "6001"},
            "rent": {"normalizedValue": "1", "correctedValue": rent},
            "areaPing": {"normalizedValue": "22.5"},
            **(cells or {}),
        }
        record = {
            "id": intake_id, "sourceId": "broker-desk", "tenantId": fixtures.TENANT,
            "heatZoneId": "HZ-01", "originalUrl": url,
            "policy": "ASSISTED_ENTRY_ONLY", "intakeMethod": "ASSISTED_MANUAL",
            "stage": "READY", "version": 1, "snapshotId": snapshot, "auditEvents": [],
            "parsedFields": {name: cell for name, cell in fields.items() if cell is not ...},
            "matchResult": match,
        }
        bundle.operator_intake_repository.save_intake(
            {key: value for key, value in record.items() if key not in lost}
        )
        before = mask_intake(principal, service.get_intake(intake_id))
        service.decide_intake(
            intake_id=intake_id, action=action, reason="Offline decision test",
            risk_summary="Offline risk disclosure", risk_acknowledged=True,
            actor_role_id="site_reviewer", actor_name=principal.subject_id,
            idempotency_key=f"offline-{intake_id}", correlation_id=f"corr-{intake_id}",
            if_match='W/"1"', target_listing_id=target,
            authorize_existing=lambda record: authorize_intake_action(
                principal, "decide", resource=record, operator_role_id="expansion-manager",
                risk_summary="Offline risk disclosure", risk_acknowledged=True),
        )
        return before, mask_intake(principal, service.get_intake(intake_id))

    _, first = decide("INTAKE-A", "create", "52000", "snap-a", None)
    listed = first["matchResult"]["targetListingId"]
    match = None if held == "none" else {
        "outcome": "REVISION", "outcomeLabel": "版本更新", "confidence": 0.92,
        "targetListingId": listed if held == "same" else "L-other",
        "agreeingSignals": [{"key": "address"}], "contradictingSignals": [{"key": "rent"}],
        "summary": "held",
    }
    rows_before = listings()
    before, after = decide("INTAKE-B", action, "54000", snapshot, match,
                           listed if action == "revise" else None, url, cells, lost)
    rows_after = listings()
    bundle.engine.close()
    return {"before": before, "after": after, "rows_before": rows_before,
            "rows_after": rows_after, "scoped": listed}


_NATIVE_DECISIONS = [
    *((action, held, "snap-b") for action in ("create", "revise", "quarantine", "reject")
      for held in ("same", "other", "none")),
    ("duplicate", "same", "snap-b"),
    ("create", "none", None),  # a manual entry without any snapshot
]


@pytest.mark.parametrize("action,held,snapshot", _NATIVE_DECISIONS)
def test_intake_rules_accept_what_the_native_owner_persists(
    tmp_path: Any, action: str, held: str, snapshot: str | None
) -> None:
    from modules.listing.application.intake_authorization import mask_intake, mask_listing
    from shared.auth import DataClassification, Principal, Role, Scope

    bj = fixtures.bj
    native = _native_decision(tmp_path, action, held, snapshot)
    states = {
        side: {path: bj.dig(native[side], path)
               for path in bj.JOURNEYS_BY_ID["intake"].state_paths}
        for side in ("before", "after")
    }
    metadata = native["after"]["auditEvents"][-1]["metadata"]
    # The owner records the match history; mask_intake never serves it.
    assert "matchResult" not in metadata["beforeAfter"]
    decision = {
        "action": action, "before_state": states["before"], "after_state": states["after"],
        "scoped_target_listing_id": native["scoped"],
    }
    assert bj.intake_decision_outcome_valid(**decision) is True
    target_id = native["after"]["matchResult"]["targetListingId"]
    expected = bj.intake_match_after(action, native["before"]["matchResult"] or {}, target_id)
    assert {k: native["after"]["matchResult"].get(k) for k in expected} == expected

    for path, value in {
        "matchResult.targetListingId": "L-9999", "matchResult.outcome": "EXACT_DUPLICATE",
        "matchResult.outcomeLabel": "x", "matchResult.confidence": True, "stage": "PARSING",
        "version": 3, "snapshotId": "snap-x", "sourceId": "other",
    }.items():
        assert states["after"][path] != value
        tampered = {**decision, "after_state": {**states["after"], path: value}}
        assert bj.intake_decision_outcome_valid(**tampered) is False, path

    # The offline double serves the same evidence shape as the owner.
    web = fixtures.BusinessWeb()
    fixtures.run(web, scope=_intake_scope(action))
    double = web.intake["auditEvents"][-1]["metadata"]
    assert set(double["beforeAfter"]) == set(metadata["beforeAfter"])
    if held == "same":
        assert set(web.intake["matchResult"]) == set(native["after"]["matchResult"])

    # Nothing of the submission moves, also where the source URL is masked.
    internal = Principal(
        fixtures.account_id("intake.manager"), frozenset({Role.SITE_REVIEWER}),
        Scope(tenant_id=fixtures.TENANT, clearance=DataClassification.INTERNAL),
    )
    masked = {side: mask_intake(internal, native[side]) for side in ("before", "after")}
    assert native["before"]["originalUrl"] and masked["before"]["originalUrl"] is None
    for view in (native, masked):
        assert bj.intake_submission_changes(view["before"], view["after"]) == []
        assert bj.intake_malformed_fields(view["before"], action) == []
        assert bj.intake_unusable_fields(action, view["before"]["parsedFields"]) == []

    if action not in {"create", "revise", "duplicate"}:
        assert native["rows_after"] == native["rows_before"]
        return
    row = native["rows_after"][target_id]
    prior = native["rows_before"].get(target_id)
    assert bj.find_surrogate_values(row) == []
    for intake, held_row, served in (
        (native["before"], prior, row),
        (masked["before"], prior and mask_listing(internal, prior), mask_listing(internal, row)),
    ):
        source = bj.intake_listing_source(action, intake, held_row)
        assert bj.intake_listing_source_kept(served, source)
    assert source["address"] == "Manual address 1" and source["heatZoneId"] == "HZ-01"
    assert source["sourceListingId"] == "6001"
    facts = bj.intake_effective_facts(native["before"]["parsedFields"])
    assert facts == {"rentPerMonth": "54000", "areaPing": "22.5"}
    kept_before, kept_after = (
        None if source is None else {key: source.get(key) for key in bj.INTAKE_TARGET_FIELDS}
        for source in (prior, row)
    )
    arguments = {
        "action": action, "before_listing": kept_before, "after_listing": kept_after,
        "target_listing_id": target_id, "tenant_id": fixtures.TENANT,
        "source_id": "broker-desk", "snapshot_id": snapshot, "intake_facts": facts,
        "audit_metadata": metadata,
    }
    assert bj.intake_target_listing_valid(**arguments) is True
    for field, value in (
        ("sourceEvidence", ["snap-x"]), ("tenantId", fixtures.FOREIGN_TENANT),
        ("status", "archived"), ("areaPing", None), ("rentPerMonth", True), ("floor", "fixture"),
    ):
        tampered = {**arguments, "after_listing": {**kept_after, field: value}}
        assert bj.intake_target_listing_valid(**tampered) is False, field
    if action != "create":
        foreign = {**kept_before, "tenantId": fixtures.FOREIGN_TENANT}
        assert bj.intake_target_listing_valid(
            **{**arguments, "before_listing": foreign}
        ) is False


def test_intake_constants_are_the_owners() -> None:
    from modules.external_data.application import assisted_intake

    assert fixtures.bj.INTAKE_STAGES == frozenset(assisted_intake.INTAKE_STAGES)
    cells = {
        "rent": {"normalizedValue": "1", "correctedValue": "2"},
        "areaPing": {"normalizedValue": "3", "correctedValue": ""},
    }
    owner = assisted_intake.effective_fields(cells)
    facts = fixtures.bj.intake_effective_facts(cells)
    assert facts == {"rentPerMonth": owner["rent"], "areaPing": owner["areaPing"]}


@pytest.mark.parametrize("target", ["policy", "sourceId", "captured", "evidence", "target_dropped"])
def test_resealed_intake_source_or_target_evidence_tamper_is_blocked(target: str) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope("revise"))
    intake = receipt["journeys"]["intake"]
    if target in {"policy", "sourceId"}:
        intake["after"]["state"][target] = "SOURCE_BLOCKED"
    elif target == "captured":
        intake["captured"]["intake_policy"] = "APPROVED_RETRIEVAL"
    elif target == "evidence":
        intake["captured"]["intake_target_after"]["sourceEvidence"] = ["EV-LI-6001-REVISION"]
    else:
        del intake["captured"]["intake_target_after"]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    _assert_gate_refuses(receipt, "intake")


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize(
    "fault,check",
    [
        ("foreign_tenant", "read:target_listing_binding"),
        ("no_tenant", "read:target_listing_binding"),
        ("missing", "read:target_listing_binding"),
        ("contradicting_rows", "read:listing_inventory"),
        ("row_without_id", "read:listing_inventory"),
    ],
)
def test_intake_target_before_the_write_must_be_one_authorized_row(
    action: str, fault: str, check: str
) -> None:
    def change(payload: dict[str, Any]) -> None:
        rows = payload["listings"]
        target = next(row for row in rows if row["id"] == "L-2024")
        if fault == "foreign_tenant":
            target["tenantId"] = fixtures.FOREIGN_TENANT
        elif fault == "no_tenant":
            del target["tenantId"]
        elif fault == "missing":
            rows.remove(target)
        elif fault == "contradicting_rows":
            rows.append({**target, "tenantId": fixtures.FOREIGN_TENANT})
        else:
            rows.append({"tenantId": fixtures.TENANT})

    # Only the first reply is wrong: no later GET may stand in for it.
    web = _OneReplyWeb("GET", LISTINGS_PATH, change, lambda payload: web.changed == 0)
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", check, status="BLOCKED")
    assert receipt["journeys"]["intake"]["requests"]["business_writes"] == 0
    assert not web.writes_to("/network-listings/") and not web.writes_to("/canonical-intakes")


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize("value", [fixtures.FOREIGN_TENANT, None, ["x"]])
@pytest.mark.parametrize("side", ["before", "after"])
def test_resealed_intake_target_of_another_tenant_is_blocked(
    action: str, value: Any, side: str
) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    receipt["journeys"]["intake"]["captured"][f"intake_target_{side}"]["tenantId"] = value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    _assert_gate_refuses(receipt, "intake")


# Times that have no UTC instant ---------------------------------------------

UNDERFLOW, OVERFLOW = "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"


# A naive prior time is refused here too, before any write (it used to be
# noticed only after the solve had been written).
@pytest.mark.parametrize("bad_time", [UNDERFLOW, OVERFLOW, "2026-10-08T06:00:00"])
@pytest.mark.parametrize("source", ["scenario", "rebalance"])
def test_expansion_prior_time_without_utc_instant_blocks_before_any_write(
    source: str, bad_time: str
) -> None:
    web, ui = fixtures.BusinessWeb(), fixtures.OfflineUi()
    if source == "scenario":
        web.scenario["solve"]["solved_at"] = bad_time
    else:
        web.rebalance["netPlanJob"] = {"id": "NP-SCN-31", "completedAt": bad_time}
    receipt, _, _ = fixtures.run(web, ui=ui)
    _assert_only_journey_fails(receipt, "expansion", "read:prior_solve_time", status="BLOCKED")
    assert receipt["journeys"]["expansion"]["requests"]["business_writes"] == 0
    assert ui.calls == []


@pytest.mark.parametrize("bad_time", [UNDERFLOW, OVERFLOW])
def test_expansion_new_solve_time_without_utc_instant_stops_before_ui(bad_time: str) -> None:
    web = _OneReplyWeb(
        "POST", SOLVE_PATH, lambda p: p["store"]["netPlanJob"].update(completedAt=bad_time)
    )
    ui = fixtures.OfflineUi()
    receipt, _, _ = fixtures.run(web, ui=ui)
    _assert_only_journey_fails(receipt, "expansion", "write:solve:fresh_projection")
    assert ui.calls == []


@pytest.mark.parametrize("bad_time", [UNDERFLOW, OVERFLOW])
@pytest.mark.parametrize("target", ["before", "previous", "completed"])
def test_resealed_time_without_utc_instant_is_an_itemized_expansion_failure(
    target: str, bad_time: str
) -> None:
    receipt, _, _ = fixtures.run()
    expansion = receipt["journeys"]["expansion"]
    if target == "before":
        expansion["before"]["state"]["solve.solved_at"] = bad_time
    elif target == "previous":
        expansion["captured"]["previous_solve_completed_at"] = bad_time
    else:
        expansion["captured"]["solve_completed_at"] = bad_time
        expansion["after"]["state"]["solve.solved_at"] = bad_time
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:expansion"}
    checks = fixtures.bj.verify_receipt(
        receipt, expected_sha=fixtures.SHA, expected_digest=fixtures.DIGEST, release_profile="full"
    )
    detail = next(c.detail for c in checks if c.name == "business_journey:expansion")
    assert "solve time not comparable in UTC" in detail
    _assert_gate_refuses(receipt, "expansion")


def test_unprocessable_evidence_fails_its_journey_and_never_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good, _, _ = fixtures.run()

    def overflow(*_: Any, **__: Any) -> Any:
        raise OverflowError("date value out of range")

    with monkeypatch.context() as patch:
        patch.setattr(fixtures.bj.JourneyRunner, "verify_intake_outcome", overflow)
        receipt, _, _ = fixtures.run()
    _assert_only_journey_fails(receipt, "intake", "payload:unprocessable")

    with monkeypatch.context() as patch:
        patch.setattr(fixtures.bj, "netplan_disclosure_ready", overflow)
        assert fixtures.failing_checks(good) == {"business_journey:expansion"}


# A decision grants only what it names ----------------------------------------


def _recorded_decisions(client: Any, log: Any, step: Any, variables: Any, roles: str, persona: str):
    """Send one journey request to the real application; return what it recorded."""

    correlation = f"calibrate-{uuid4()}"
    headers = {
        "x-subject-id": APPROVER, "x-roles": roles, "x-tenant-id": "tenant-a",
        "x-store-ids": variables["record"].get("store_id", ""),
        "x-correlation-id": correlation, "idempotency-key": correlation, "if-match": 'W/"1"',
        **({"x-operator-role": persona} if persona else {}),
    }
    path = fixtures.bj.render(step.path, variables, quote=True)
    client.request(step.method, path, headers=headers, **({"json": {}} if step.method == "POST" else {}))
    return path.split("?")[0], [
        (event.outcome, event.action, event.resource)
        for event in log.list_events()
        if event.correlation_id == correlation and event.event_type == AUTHZ
    ]


def test_runner_authorizations_are_what_the_product_records() -> None:
    # Review round 19: the double recorded URLs the product never records. The
    # records do not exist here (404/422), but the route guard has decided first.
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from shared.audit.events import InMemoryAuditLog

    bj = fixtures.bj
    log = InMemoryAuditLog()
    client = TestClient(create_app(audit_log=log), raise_server_exceptions=False)
    scope = fixtures.scope_document()["journeys"]
    seen = set()
    for spec in bj.JOURNEYS:
        for step in (spec.read, *spec.extra_reads, *spec.writes):
            actions = sorted(spec.writes_allowed.get(step.name, {""}))
            for action in actions:
                variables = {"record": scope[spec.journey_id]["records"],
                             "foreign": scope[spec.journey_id]["foreign_records"],
                             "write": {step.name: {"action": action}}}
                # expansion_user adds the listing grants some single roles lack.
                roles = ",".join([*sorted(spec.actor_roles[step.actor]), "expansion_user"])
                path, recorded = _recorded_decisions(
                    client, log, step, variables, roles, spec.operator_role_for(step.actor)
                )
                expected = bj.expected_authorization(step, action)
                assert ("allow", *expected) in recorded, (spec.journey_id, step.name, action, recorded)
                assert fixtures.guard_of(step.method, path) == expected
                seen.add((spec.journey_id, step.name))
        if "approver" in spec.granted_actors:
            assert spec.readback.path == spec.read.path
            assert spec.readback.authorization == spec.read.authorization
    assert len(seen) == 6 + 11 + 10  # reads, extra reads, writes


def test_policy_probe_authorization_is_what_the_product_records() -> None:
    # POST /canonical-intakes needs its PostgreSQL owner; its authorization does not.
    from modules.listing.application.intake_authorization import (
        authorize_intake_action,
        native_intake_authorization_resource,
    )
    from shared.audit.events import InMemoryAuditLog
    from shared.auth import Principal, Role, Scope

    log = InMemoryAuditLog()
    authorize_intake_action(
        Principal(subject_id=APPROVER, roles=frozenset({Role.SITE_REVIEWER}),
                  scope=Scope(tenant_id=fixtures.TENANT)),
        "submit_url",
        resource=native_intake_authorization_resource(
            {"scope": {"tenant_id": fixtures.TENANT}}, graph=None
        ),
        audit_log=log,
        correlation_id="calibrate",
    )
    submit = fixtures.bj.JOURNEYS_BY_ID["intake"].policy.submit
    (event,) = log.list_events()
    assert (event.event_type, event.outcome) == (AUTHZ, "allow")
    assert (event.action, event.resource) == fixtures.bj.expected_authorization(submit)
    assert fixtures.guard_of(submit.method, submit.path) == submit.authorization


class _MisnamedDecisionWeb(fixtures.BusinessWeb):
    """Serve the decision of one matching request under another name, once."""

    def __init__(self, method: str, path: str, actor: str, change: Any, when: Any = None) -> None:
        super().__init__()
        self.target = (method, path, actor)
        self.change, self.when = change, when or (lambda web: True)
        self.changed = 0

    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        start = len(self.audit)
        resp = super().request(method, path, **kwargs)
        called, full, actor = self.calls[-1]
        if not self.changed and (called, full.split("?")[0], actor) == self.target and self.when(self):
            for event in self.audit[start:]:
                if event["event_type"] == AUTHZ:
                    event.update(self.change)
                    self.changed += 1
        return resp


def _route(journey_id: str, step: Any) -> str:
    entry = fixtures.scope_document()["journeys"][journey_id]
    return fixtures.bj.render(
        step.path,
        {"record": entry["records"], "foreign": entry["foreign_records"], "write": entry["writes"]},
        quote=True,
    ).split("?")[0]


_GRANTS = [
    (spec.journey_id, slot) for spec in fixtures.bj.JOURNEYS for slot in spec.granted_actors
]


@pytest.mark.parametrize(
    "journey_id,slot,change",
    [
        *((j, slot, {"action": "create"}) for j, slot in _GRANTS),
        *((j, slot, {"resource": "avm"}) for j, slot in _GRANTS),
        ("expansion", "approver", {"action": "create", "resource": "priceops"}),
        ("expansion", "approver", {"resource": "netplan/RB-801"}),
        ("expansion", "approver", {"resource": SCENARIO_PATH}),
        ("expansion", "approver", {"action": ["view"]}),
        ("expansion", "approver", {"resource": None}),
    ],
)
def test_grant_for_another_action_or_resource_blocks_before_any_write(
    journey_id: str, slot: str, change: dict[str, Any]
) -> None:
    spec = fixtures.bj.JOURNEYS_BY_ID[journey_id]
    step = fixtures.bj.grant_step(spec, slot)
    web = _MisnamedDecisionWeb(
        step.method, _route(journey_id, step), fixtures.ACTORS[journey_id][slot], change
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    entry = receipt["journeys"][journey_id]
    assert entry["preflight_passed"] is False
    assert entry["requests"]["business_writes"] == 0
    assert entry["requests"]["worker_or_provider_triggers"] == 0
    assert slot not in entry["actor"]["verified_grants"]
    accounts = set(fixtures.ACTORS[journey_id].values())
    assert not [c for c in web.calls if c[0] == "POST" and c[1] != "/login" and c[2] in accounts]
    _assert_only_journey_fails(
        receipt, journey_id, f"grant:{slot}_served_decision", status="BLOCKED"
    )


@pytest.mark.parametrize(
    "change",
    [{"action": "create", "resource": "priceops"}, {"action": "approve"}, {"resource": "listing"},
     {"resource": "netplan/NP-SCN-99"}],
)
def test_approver_readback_decision_must_name_this_read(change: dict[str, Any]) -> None:
    web = _MisnamedDecisionWeb(
        "GET", SCENARIO_PATH, fixtures.ACTORS["expansion"]["approver"], change, _approver_readback
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "readback:approver_served_decision")


_WRITES = [
    (spec.journey_id, step)
    for spec in fixtures.bj.JOURNEYS
    for step in (*spec.writes, *((spec.policy.submit,) if spec.policy else ()))
]


@pytest.mark.parametrize("change", [{"action": "view"}, {"resource": "avm"}])
@pytest.mark.parametrize(
    "journey_id,step", _WRITES, ids=[f"{journey_id}-{step.name}" for journey_id, step in _WRITES]
)
def test_write_authorized_for_something_else_is_not_audited(
    journey_id: str, step: Any, change: dict[str, Any]
) -> None:
    # Skip the cross-tenant 404 refusal probe on the same export route so the
    # test exercises the actual export write's authorization audit decision.
    when = (
        (lambda web: any(e.get("event_type") == "audit.evidence_export.v1" for e in web.audit))
        if (journey_id, step.name) == ("governance", "export_evidence_package")
        else None
    )
    web = _MisnamedDecisionWeb(
        step.method, _route(journey_id, step), fixtures.ACTORS[journey_id][step.actor], change, when
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, journey_id, f"audit:{step.name}")


@pytest.mark.parametrize("first", [True, False])
def test_object_level_decisions_beside_the_route_guard_are_not_the_grant(first: bool) -> None:
    class ObjectDecisionWeb(fixtures.BusinessWeb):
        """The native NetPlan owner also records one decision per scenario entity."""

        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            start = len(self.audit)
            resp = super().request(method, path, **kwargs)
            if "/netplan/scenarios/" in path and len(self.audit) > start:
                guard = next(e for e in self.audit[start:] if e["event_type"] == AUTHZ)
                row = {**deepcopy(guard), "event_id": f"object-{guard['event_id']}",
                       "resource": "netplan/RB-801"}
                self.audit.insert(start if first else len(self.audit), row)
            return resp

    receipt, _, _ = fixtures.run(ObjectDecisionWeb())
    _assert_full(receipt)
    for grant in receipt["journeys"]["expansion"]["actor"]["verified_grants"].values():
        assert (grant["action"], grant["resource"]) == ("view", "netplan")


@pytest.mark.parametrize("value", ["create", "netplan/RB-801", "", None, ["view"], 1])
@pytest.mark.parametrize("key", ["action", "resource"])
def test_resealed_decision_for_another_action_or_resource_is_blocked(key: str, value: Any) -> None:
    receipt, _, _ = fixtures.run()
    for spec in fixtures.bj.JOURNEYS:
        entry = receipt["journeys"][spec.journey_id]
        decisions = [(grant, key) for grant in entry["actor"]["verified_grants"].values()]
        decisions += [(ref, f"authorization_{key}") for ref in entry["audit_refs"]]
        if "approver_readback" in entry["captured"]:
            decisions.append((entry["captured"]["approver_readback"]["served_decision"], key))
        assert len(decisions) == len(spec.granted_actors) + len(entry["audit_refs"]) + (
            "approver" in spec.granted_actors
        )
        for decision, name in decisions:
            held = decision[name]
            if value == held:  # e.g. the PriceOps submit really is a ``create``
                continue
            for tampered in ({**decision, name: value},
                             {k: v for k, v in decision.items() if k != name}):
                original = dict(decision)
                decision.clear()
                decision.update(tampered)
                fixtures.reseal(receipt)
                assert fixtures.failing_checks(receipt) == {f"business_journey:{spec.journey_id}"}
                decision.clear()
                decision.update(original)
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == set()
    receipt["journeys"]["expansion"]["actor"]["verified_grants"]["approver"][key] = value
    fixtures.reseal(receipt)
    _assert_gate_refuses(receipt, "expansion")


# The receipt holds the states the runner would refuse before writing ---------

GOVERNANCE_STATUS = fixtures.bj.JOURNEYS_BY_ID["governance"].state_paths[0]


def test_admitted_values_are_kept_in_the_receipt_state() -> None:
    for spec in fixtures.bj.JOURNEYS:
        assert set(spec.allowed_values) <= set(spec.state_paths)


def _set_issue(web: Any, value: Any) -> None:
    web.issue["status"] = value


def _set_approval(web: Any, value: Any) -> None:
    web.governance["approvals"][0]["status"] = value


def _set_policy(web: Any, value: Any) -> None:
    web.intake["policy"] = value


def _set_scenario(web: Any, value: Any) -> None:
    web.scenario["status"] = value


@pytest.mark.parametrize(
    "journey_id,path,value,serve,check",
    [
        *(("operations", "issue.status", value, _set_issue, "read:transition_admission")
          for value in ("closed", "triaged", "assigned", "observing")),
        *(("governance", GOVERNANCE_STATUS, value, _set_approval, "read:read_governance:status")
          for value in ("approved", "returned", "rejected")),
        *(("intake", "policy", value, _set_policy, "read:read_intake:policy")
          for value in ("SOURCE_BLOCKED", "POLICY_UNKNOWN")),
        *(("expansion", "status", value, _set_scenario, "read:operator_solve_binding")
          for value in ("pending_approval", "solved")),
    ],
)
def test_state_the_runner_refuses_before_writing_is_refused_in_a_receipt(
    journey_id: str, path: str, value: str, serve: Any, check: str
) -> None:
    web = fixtures.BusinessWeb()
    serve(web, value)
    refused, _, _ = fixtures.run(web)
    entry = refused["journeys"][journey_id]
    assert entry["requests"]["business_writes"] == 0
    assert entry["requests"]["worker_or_provider_triggers"] == 0
    _assert_only_journey_fails(refused, journey_id, check, status="BLOCKED")

    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"][journey_id]
    entry["before"]["state"][path] = value
    if journey_id == "expansion":  # the approver was served the same state
        entry["captured"]["approver_read"]["identity"]["state"][path] = value
    if journey_id == "intake":  # consistently, as review round 19 resealed it
        entry["after"]["state"][path] = value
        entry["captured"]["intake_policy"] = value
        entry["write_readbacks"]["decide"]["policy"] = value
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    _assert_gate_refuses(receipt, journey_id)


def test_duplicate_needs_the_match_it_confirms_before_the_decision() -> None:
    web = fixtures.BusinessWeb()
    receipt, _, _ = fixtures.run(web, scope=_intake_scope("duplicate"))
    _assert_full(receipt)
    before = receipt["journeys"]["intake"]["before"]["state"]
    assert before["matchResult.targetListingId"] == "L-2024"
    for value in ("L-9999", None):
        before["matchResult.targetListingId"] = value
        fixtures.reseal(receipt)
        assert fixtures.failing_checks(receipt) == {"business_journey:intake"}
    _assert_gate_refuses(receipt, "intake")


@pytest.mark.parametrize(
    "journey_id,check",
    [
        ("operations", "read:transition_admission"),
        ("growth", "read:price_action_admission"),
        ("growth", "grant:marketer_served_decision"),
        ("expansion", "grant:approver_served_decision"),
        ("expansion", "read:operator_solve_binding"),
        ("expansion", "preflight:existing_disclosure_prerequisite"),
        ("governance", "read:read_governance:status"),
        ("intake", "read:read_intake:policy"),
        ("franchise", "grant:primary_tenant_binding"),
    ],
)
def test_receipt_without_a_preflight_admission_check_is_blocked(journey_id: str, check: str) -> None:
    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"][journey_id]
    kept = [row for row in entry["checks"] if row["name"] != check]
    assert len(kept) == len(entry["checks"]) - 1
    entry["checks"] = kept
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    _assert_gate_refuses(receipt, journey_id)


@pytest.mark.parametrize("value", [1, 1.0, "true", False, None])
def test_release_profile_validity_must_be_json_true(value: Any) -> None:
    # Review round 19: ``1 == 1.0 == True``.
    web = fixtures.BusinessWeb()
    receipt, _, _ = fixtures.run(web, api=fixtures.RuntimeApi(valid=value))
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert web.calls == []
    assert receipt["summary"]["full_acceptance_eligible"] is False

    web = fixtures.BusinessWeb()
    web.release_identity["release_profile_valid"] = value
    receipt, _, _ = fixtures.run(web)
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    for entry in receipt["journeys"].values():
        assert entry["first_failure"]["check"] == "runtime:bff_release_binding"
        assert entry["requests"]["business_writes"] == 0
        assert entry["requests"]["worker_or_provider_triggers"] == 0
    assert not web.business_writes

    for source in ("api", "bff"):
        receipt, _, _ = fixtures.run()
        _SERVED[source](receipt)["release_profile_valid"] = value
        _assert_release_refused(receipt, fixtures.DIGEST, {"business_journeys:sealed_profile"})


@pytest.mark.parametrize("key", ["job_report_count", "campaign_configuration_revision"])
def test_resealed_job_counts_are_numbers(key: str) -> None:
    receipt, _, _ = fixtures.run()
    (ref,) = receipt["journeys"]["growth"]["job_refs"]
    assert type(ref[key]) is int and ref[key] == 1
    ref[key] = True
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:growth"}
    _assert_gate_refuses(receipt, "growth")


# Intake decision, listing and audit agree (review round 20) ------------------

LIVE, OUTCOME = "readback:target_listing_live", "readback:intake_decision_outcome"


def _resealed_refusal(receipt: dict[str, Any], journey_id: str = "intake") -> None:
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {f"business_journey:{journey_id}"}
    _assert_gate_refuses(receipt, journey_id)


_LISTING_FAULTS = [
    ("floor", "fixture", LIVE),
    ("sourceUrl", "https://fixture.invalid/asset", LIVE),
    ("sourceUrl", "https://other-portal.example.invalid/1", OUTCOME),
    ("hardRuleSummary", "fixture", LIVE),
    ("status", "archived", OUTCOME),
    ("status", "watching", OUTCOME),
    ("areaPing", None, OUTCOME),
    ("areaPing", "22.0", OUTCOME),
    ("areaPing", float("nan"), OUTCOME),
    ("areaPing", True, OUTCOME),
    ("rentPerMonth", 1.0, OUTCOME),
    ("rentPerMonth", -54000.0, OUTCOME),
    ("floor", "9F", OUTCOME),
    ("floor", None, OUTCOME),
]


@pytest.mark.parametrize("field,value,check", _LISTING_FAULTS)
def test_created_listing_readback_must_be_the_one_the_owner_writes(
    field: str, value: Any, check: str
) -> None:
    web = _OneReplyWeb(
        "GET",
        LISTINGS_PATH,
        lambda p: next(row for row in p["listings"] if row["id"] == "L-2030").update({field: value}),
        lambda p: any(row["id"] == "L-2030" for row in p["listings"]),
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", check)

    if field in fixtures.bj.INTAKE_TARGET_FIELDS:
        receipt, _, _ = fixtures.run()
        receipt["journeys"]["intake"]["captured"]["intake_target_after"][field] = value
        _resealed_refusal(receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize("field,check", [("sourceUrl", OUTCOME), ("snapshotId", OUTCOME), ("note", LIVE)])
def test_existing_target_keeps_its_own_provenance(action: str, field: str, check: str) -> None:
    value = "fixture" if check == LIVE else "https://other-portal.example.invalid/1"
    web = _OneReplyWeb(
        "GET",
        LISTINGS_PATH,
        lambda p: p["listings"][0].update({field: value}),
        lambda p: p["listings"][0]["status"] == "watching",
    )
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", check)


@pytest.mark.parametrize("name", ["rentPerMonth", "areaPing"])
@pytest.mark.parametrize("action", ["create", "revise"])
def test_resealed_listing_must_carry_the_intakes_own_facts(action: str, name: str) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    captured = receipt["journeys"]["intake"]["captured"]
    facts = captured["intake_effective_facts"]
    assert facts == {"rentPerMonth": 54000.0, "areaPing": 22.0, "floor": "2F"}
    for value in (facts[name] + 1, True, None):
        captured["intake_effective_facts"] = {**facts, name: value}
        _resealed_refusal(receipt)
    del captured["intake_effective_facts"]
    _resealed_refusal(receipt)


def test_manual_intake_without_snapshot_still_creates_its_listing() -> None:
    web = fixtures.BusinessWeb()
    web.intake["snapshotId"] = None
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    after = receipt["journeys"]["intake"]["captured"]["intake_target_after"]
    assert (after["snapshotId"], after["sourceEvidence"], after["status"]) == (None, [], "new")


class _DecidedWeb(fixtures.BusinessWeb):
    """The decide reply and the durable record agree on the same wrong outcome."""

    def __init__(self, change: Any) -> None:
        super().__init__()
        self.change = change
        self.changed = 0

    def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
        resp = super().request(method, path, **kwargs)
        if method == "POST" and path == f"{INTAKE_PATH}/decide" and resp.status == 200:
            self.change(self.intake)
            self.changed += 1
            resp = fixtures.Resp(200, deepcopy(self.intake))
        return resp


def _retarget(intake: dict[str, Any]) -> None:
    intake["matchResult"]["targetListingId"] = "L-9999"
    intake["auditEvents"][-1]["metadata"]["targetListingId"] = "L-9999"


@pytest.mark.parametrize("held", [True, False], ids=["matched", "unmatched"])
@pytest.mark.parametrize("action", ["reject", "quarantine"])
def test_refusing_an_intake_keeps_the_match_it_had(action: str, held: bool) -> None:
    web = fixtures.BusinessWeb()
    if not held:
        web.intake["matchResult"] = None
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_full(receipt)
    entry = receipt["journeys"]["intake"]
    for side in ("before", "after"):
        target = entry[side]["state"]["matchResult.targetListingId"]
        assert target == ("L-2024" if held else None)

    wrong = _DecidedWeb(_retarget)
    if not held:
        wrong.intake["matchResult"] = None
    failed, _, _ = fixtures.run(wrong, scope=_intake_scope(action))
    assert wrong.changed == 1
    _assert_only_journey_fails(failed, "intake", OUTCOME)

    entry["before"]["state"]["matchResult.targetListingId"] = "L-9999"
    _resealed_refusal(receipt)


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
@pytest.mark.parametrize(
    "key,value",
    [("outcome", "POSSIBLE_MATCH"), ("outcomeLabel", "疑似重複"), ("confidence", 0.5),
     ("confidence", False), ("agreeingSignals", [{"key": "other"}]),
     ("contradictingSignals", [{"key": "other"}])],
)
def test_decision_leaves_the_match_the_owner_would(action: str, key: str, value: Any) -> None:
    web = _DecidedWeb(lambda intake: intake["matchResult"].update({key: value}))
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", OUTCOME)


def _changes(intake: dict[str, Any]) -> dict[str, Any]:
    return intake["auditEvents"][-1]["metadata"]["beforeAfter"]


_AUDIT_FAULTS = [
    ("create", "stage", {"before": "FAILED", "after": "FAILED"}),
    ("create", "stage", {"before": "PARSING", "after": "READY"}),
    ("create", "stage", {"after": "READY"}),
    ("reject", "stage", {"before": "READY", "after": "READY"}),
    ("quarantine", "stage", None),
    ("create", "listings_count", None),
    ("create", "listings_count", {"before": True, "after": 2}),
    ("create", "listings_count", {"before": 1.0, "after": 2}),
    ("create", "listings_count", {"before": 1, "after": 1}),
    ("create", "listings_count", {"before": -1, "after": 0}),
    ("duplicate", "target_evidence_count", {"before": True, "after": 2}),
    ("duplicate", "target_evidence_count", {"before": 1, "after": 2.0}),
    ("duplicate", "target_evidence_count", {"before": 1, "after": 3}),
    ("revise", "target_rent", {"before": True, "after": 54000.0}),
    ("revise", "target_area", {"before": 20.0, "after": 20.0}),
    # Never served over HTTP; a copy may not contradict the served match.
    ("reject", "matchResult", {"before": {}, "after": {}}),
    ("create", "matchResult", None),
]


@pytest.mark.parametrize("action,change,value", _AUDIT_FAULTS)
def test_decision_audit_must_tell_the_same_story_as_the_record(
    action: str, change: str, value: Any
) -> None:
    web = _DecidedWeb(lambda intake: _changes(intake).update({change: value}))
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", OUTCOME)

    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    _assert_full(receipt)
    _changes(receipt["journeys"]["intake"]["after"]["state"])[change] = value
    _resealed_refusal(receipt)


@pytest.mark.parametrize("fault", ["extra_row", "rewritten_row", "lost_row"])
def test_decision_appends_one_row_to_an_unchanged_trail(fault: str) -> None:
    old = {"id": "AUD-INTAKE-0", "action": "intake.correct", "metadata": {"count": 1}}
    web = fixtures.BusinessWeb()
    web.intake["auditEvents"] = [deepcopy(old)]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    trail = receipt["journeys"]["intake"]["after"]["state"]["auditEvents"]
    assert trail[0] == old and len(trail) == 2
    if fault == "extra_row":
        trail.insert(1, {**old, "id": "AUD-INTAKE-X"})
    elif fault == "rewritten_row":
        trail[0]["metadata"]["count"] = True
    else:
        del trail[0]
    _resealed_refusal(receipt)


@pytest.mark.parametrize(
    "path,value,check",
    [
        ("stage", None, "read:read_intake:provenance"),
        ("stage", "INVENTED", "read:read_intake:stage"),
        ("stage", ["READY"], "read:read_intake:stage"),
        ("matchResult", ["L-2024"], "read:decision_admission"),
        ("matchResult", {"targetListingId": 2024}, "read:decision_admission"),
        ("matchResult", {"targetListingId": ""}, "read:decision_admission"),
    ],
)
def test_intake_state_the_decision_cannot_start_from(path: str, value: Any, check: str) -> None:
    web = fixtures.BusinessWeb()
    web.intake[path] = value
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", check, status="BLOCKED")
    requests = receipt["journeys"]["intake"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0
    assert not web.writes_to("/network-listings/") and not web.writes_to("/canonical-intakes")

    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"]["intake"]
    if path == "stage":  # the audit says the same
        entry["before"]["state"]["stage"] = value
        _changes(entry["after"]["state"])["stage"]["before"] = value
    else:
        served = value.get("targetListingId") if isinstance(value, dict) else value
        entry["before"]["state"]["matchResult.targetListingId"] = served
    _resealed_refusal(receipt)


def test_duplicate_of_another_match_is_refused_before_any_write() -> None:
    web = fixtures.BusinessWeb()
    web.intake["matchResult"]["targetListingId"] = "L-9999"
    receipt, _, _ = fixtures.run(web, scope=_intake_scope("duplicate"))
    _assert_only_journey_fails(receipt, "intake", "read:decision_admission", status="BLOCKED")
    requests = receipt["journeys"]["intake"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize(
    "journey_id,path",
    [
        (spec.journey_id, path)
        for spec in fixtures.bj.JOURNEYS
        for path in (*spec.provenance_paths, *spec.model_provenance_paths)
        if path in spec.state_paths
    ],
)
def test_resealed_state_before_the_write_needs_its_provenance(journey_id: str, path: str) -> None:
    receipt, _, _ = fixtures.run()
    spec = fixtures.bj.JOURNEYS_BY_ID[journey_id]
    state = receipt["journeys"][journey_id]["before"]["state"]
    for value in (None, "fixture"):
        state[path] = value
        problems = fixtures.bj.journey_receipt_problems(spec, receipt["journeys"][journey_id])
        wanted = "lacks provenance" if value is None else "is not live"
        assert any(wanted in problem for problem in problems)
        _resealed_refusal(receipt, journey_id)


@pytest.mark.parametrize(
    "action,check",
    [
        ("create", "read:read_intake:stage"),
        ("create", "read:decision_admission"),
        ("create", LIVE),
        ("revise", "read:target_snapshot_evidence"),
        ("reject", "read:decision_admission"),
    ],
)
def test_intake_receipt_without_a_required_check_is_blocked(action: str, check: str) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    _assert_full(receipt)
    entry = receipt["journeys"]["intake"]
    kept = [row for row in entry["checks"] if row["name"] != check]
    assert len(kept) == len(entry["checks"]) - 1
    entry["checks"] = kept
    _resealed_refusal(receipt)


# The submission stays as it was read (review round 21) -----------------------

SUBMISSION, FIELDS = "readback:intake_submission_unchanged", "read:decision_fields"


def test_submitted_field_rules_are_the_owners() -> None:
    from modules.external_data.application import assisted_intake as owner

    bj = fixtures.bj
    assert bj.INTAKE_REQUIRED_FIELDS == owner.ASSISTED_ENTRY_REQUIRED_FIELDS
    for value in (None, "", "0", 0, -1, "x", "54000", 22.5):
        for corrected in (None, "", "7"):
            cells = {
                "address": {"normalizedValue": "Offline road 1"},
                "rent": {"normalizedValue": value, "correctedValue": corrected},
                "areaPing": {"normalizedValue": "20"},
            }
            effective = owner.effective_fields(cells)
            assert bj.intake_effective_fields(cells) == effective
            assert bj.intake_unusable_fields("create", cells) == (
                owner.missing_assisted_entry_fields(effective)
            )


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
@pytest.mark.parametrize(
    "change",
    [
        lambda i: i["parsedFields"]["rent"].update(correctedValue=99000),
        lambda i: i["parsedFields"]["rent"].update(sourceValue="other"),
        lambda i: i["parsedFields"].pop("address"),
        lambda i: i.update(originalUrl="https://other-portal.example.invalid/1"),
        lambda i: i.update(originalUrl=None),
        lambda i: i.update(heatZoneId="HZ-99"),
        lambda i: i.update(submitter="someone-else"),
    ],
    ids=["corrected", "source_value", "field_lost", "other_site", "url_lost", "zone", "new_key"],
)
def test_decision_may_not_rewrite_the_submission(action: str, change: Any) -> None:
    web = _DecidedWeb(change)
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", SUBMISSION)
    assert "other-portal" not in json.dumps(receipt)


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_decision_reply_and_readback_both_serve_the_submission(method: str) -> None:
    web = _OneReplyWeb(
        method,
        f"{INTAKE_PATH}/decide" if method == "POST" else INTAKE_PATH,
        lambda p: p["parsedFields"]["rent"].update(correctedValue=99000),
        lambda p: p["version"] == 4,
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", SUBMISSION)


@pytest.mark.parametrize("field", ["address", "sourceListingId", "heatZoneId"])
@pytest.mark.parametrize("value", ["Other 2", None])
@pytest.mark.parametrize("action", ["create", "revise", "duplicate"])
def test_decided_listing_is_at_and_from_the_right_place(
    action: str, value: Any, field: str
) -> None:
    listing = "L-2030" if action == "create" else "L-2024"
    status = "new" if action == "create" else "watching"
    web = _OneReplyWeb(
        "GET",
        LISTINGS_PATH,
        lambda p: next(row for row in p["listings"] if row["id"] == listing).update({field: value}),
        lambda p: any(row["id"] == listing and row["status"] == status for row in p["listings"]),
    )
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", OUTCOME)


def test_created_listing_takes_the_corrected_address_and_rent() -> None:
    web = fixtures.BusinessWeb()
    web.intake["parsedFields"]["address"]["correctedValue"] = "Corrected road 9"
    web.intake["parsedFields"]["rent"]["correctedValue"] = "61000"
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    assert web.listings[-1]["address"] == "Corrected road 9"
    facts = receipt["journeys"]["intake"]["captured"]["intake_effective_facts"]
    assert facts["rentPerMonth"] == "61000"
    # Neither the address nor the source URL is receipt evidence.
    sealed = json.dumps(receipt, ensure_ascii=False)
    for private in ("Corrected road 9", "Offline road", "broker.example.invalid"):
        assert private not in sealed


@pytest.mark.parametrize("url", ["masked", "absent"])
def test_masked_or_absent_source_url_still_passes(url: str) -> None:
    class Web(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if url == "masked":  # as mask_intake and mask_listing serve it
                for row in (resp.payload, *(resp.payload.get("listings") or [])):
                    for key in ("originalUrl", "sourceUrl"):
                        if key in row:
                            row[key], row[f"{key}_masked"] = None, True
            return resp

    web = Web()
    if url == "absent":
        web.intake["originalUrl"] = web.intake["snapshotId"] = None
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)


@pytest.mark.parametrize(
    "action,field,cell",
    [
        ("create", "address", None),
        ("create", "address", {"normalizedValue": "  "}),
        ("create", "rent", {"normalizedValue": "0"}),
        ("create", "rent", {"normalizedValue": True}),
        ("create", "areaPing", {"normalizedValue": "nan"}),
        ("create", "floor", {"normalizedValue": None, "masked": True}),
        ("revise", "rent", {"normalizedValue": None, "masked": True}),
        ("revise", "areaPing", {"normalizedValue": ""}),
    ],
)
def test_fields_the_decision_cannot_copy_block_before_any_write(
    action: str, field: str, cell: Any
) -> None:
    web = fixtures.BusinessWeb()
    web.intake["parsedFields"][field] = cell
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    requests = receipt["journeys"]["intake"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0
    assert not web.writes_to("/network-listings/") and not web.writes_to("/canonical-intakes")


@pytest.mark.parametrize("action", ["revise", "duplicate", "quarantine", "reject"])
def test_decisions_that_do_not_need_the_address_run_without_it(action: str) -> None:
    web = fixtures.BusinessWeb()
    del web.intake["parsedFields"]["address"]
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_full(receipt)


def _full_run(journey_id: str, action: str) -> dict[str, Any]:
    if journey_id == "intake":
        receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    elif action in RESULT_KEYS:
        web, scope = _computed(action)
        receipt, _, _ = fixtures.run(web, scope=scope)
    else:
        receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    return receipt


@pytest.mark.parametrize(
    "journey_id,action",
    [
        *((journey_id, "") for journey_id in fixtures.bj.JOURNEY_IDS if journey_id != "intake"),
        *(("growth", action) for action in sorted(RESULT_KEYS)),
        *(("intake", action) for action in ("create", "revise", "duplicate", "quarantine", "reject")),
    ],
)
def test_receipt_needs_every_check_the_run_recorded(journey_id: str, action: str) -> None:
    receipt = _full_run(journey_id, action)
    spec = fixtures.bj.JOURNEYS_BY_ID[journey_id]
    entry = receipt["journeys"][journey_id]
    recorded = entry["checks"]
    for index, row in enumerate(recorded):
        entry["checks"] = recorded[:index] + recorded[index + 1 :]
        problems = fixtures.bj.journey_receipt_problems(spec, entry)
        assert problems == [f"journey missing required checks: {[row['name']]}"]
    _resealed_refusal(receipt, journey_id)


@pytest.mark.parametrize(
    "journey_id,slot",
    [(spec.journey_id, slot) for spec in fixtures.bj.JOURNEYS for slot in spec.actors],
)
def test_every_actor_needs_all_four_identity_proofs(journey_id: str, slot: str) -> None:
    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"][journey_id]
    proofs = {
        f"session:{slot}_password_login", f"session:{slot}_resolves_account",
        f"actor:{slot}_authoritative_roles", f"actor:{slot}_not_platform_admin",
    }
    recorded = entry["checks"]
    assert proofs <= {row["name"] for row in recorded}
    for proof in proofs:
        entry["checks"] = [row for row in recorded if row["name"] != proof]
        _resealed_refusal(receipt, journey_id)


def test_receipt_without_any_actor_check_is_blocked_for_all_six() -> None:
    receipt, _, _ = fixtures.run()
    for entry in receipt["journeys"].values():
        entry["checks"] = [
            row for row in entry["checks"] if not row["name"].startswith(("session:", "actor:"))
        ]
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {
        f"business_journey:{journey_id}" for journey_id in fixtures.bj.JOURNEY_IDS
    }
    _assert_gate_refuses(receipt, "expansion")


@pytest.mark.parametrize("journey_id,rows", [("expansion", "ui_checks"), ("growth", "job_refs")])
@pytest.mark.parametrize("fault", ["failed_first", "failed_last", "repeated", "unnamed", "lost"])
def test_one_recorded_outcome_per_ui_check_and_job(journey_id: str, rows: str, fault: str) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    held = receipt["journeys"][journey_id][rows]
    (only,) = held
    failed = {**only, "status": "FAILED", "exit_code": 1}
    if fault == "failed_first":
        held.insert(0, failed)
    elif fault == "failed_last":
        held.append(failed)
    elif fault == "repeated":
        held.append(deepcopy(only))
    elif fault == "unnamed":
        held.append(None)
    else:
        held.clear()
    _resealed_refusal(receipt, journey_id)


@pytest.mark.parametrize("journey_id,rows", [("operations", "ui_checks"), ("operations", "job_refs")])
def test_outcome_of_an_undeclared_ui_check_or_job_is_refused(journey_id: str, rows: str) -> None:
    receipt, _, _ = fixtures.run()
    source = {"ui_checks": "expansion", "job_refs": "growth"}[rows]
    receipt["journeys"][journey_id][rows] = deepcopy(receipt["journeys"][source][rows])
    _resealed_refusal(receipt, journey_id)


# Evidence follows the branch that ran; wrong types are not absence (round 22) --

SYNC_RESULT, STORE_BINDING = "write:adlift_job:sync_result", "read:transition_store_binding"
POST_FIELDS = fixtures.bj.ADLIFT_POST_REPORT_FIELDS


def _without_check(entry: dict[str, Any], name: str) -> None:
    kept = [row for row in entry["checks"] if row["name"] != name]
    assert len(kept) == len(entry["checks"]) - 1
    entry["checks"] = kept


@pytest.mark.parametrize(
    "lost",
    [lost for size in (1, 2, 3) for lost in combinations(POST_FIELDS, size)],
    ids="+".join,
)
@pytest.mark.parametrize("check_kept", [True, False])
def test_synchronous_adlift_post_needs_all_of_its_evidence(
    lost: tuple[str, ...], check_kept: bool
) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    _assert_full(receipt)
    growth = receipt["journeys"]["growth"]
    assert growth["job_refs"][0]["post_mode"] == "synchronous"
    for key in lost:
        del growth["job_refs"][0][key]
    if not check_kept:
        _without_check(growth, SYNC_RESULT)
    _resealed_refusal(receipt, "growth")


@pytest.mark.parametrize("mode", ["asynchronous", None, "", True, ["synchronous"], "lost"])
@pytest.mark.parametrize("stripped", [True, False])
def test_synchronous_adlift_post_cannot_be_relabelled(mode: Any, stripped: bool) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    growth = receipt["journeys"]["growth"]
    ref = growth["job_refs"][0]
    if mode == "lost":
        del ref["post_mode"]
    else:
        ref["post_mode"] = mode
    if stripped:  # the sync_result check still tells which branch ran
        for key in POST_FIELDS:
            del ref[key]
    _resealed_refusal(receipt, "growth")


@pytest.mark.parametrize("fault", ["check", "field", "relabelled", "unlabelled"])
def test_asynchronous_adlift_post_claims_no_synchronous_result(fault: str) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    growth = receipt["journeys"]["growth"]
    ref = growth["job_refs"][0]
    assert ref["post_mode"] == "asynchronous" and not set(POST_FIELDS) & set(ref)
    if fault == "check":
        growth["checks"].append({**growth["checks"][0], "name": SYNC_RESULT})
    elif fault == "field":
        ref["post_report_provenance"] = deepcopy(ref["job_report_provenance"])
    elif fault == "relabelled":
        ref["post_mode"] = "synchronous"
    else:
        del ref["post_mode"]
    _resealed_refusal(receipt, "growth")


@pytest.mark.parametrize(
    "key,value",
    [("post_report_count", True), ("post_report_count", 2), ("post_report_campaign_ids", ["CMP-x"]),
     ("post_report_campaign_ids", []), ("post_report_provenance", {}), ("post_report_provenance", None)],
)
def test_contradicting_synchronous_adlift_evidence_is_blocked(key: str, value: Any) -> None:
    receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    receipt["journeys"]["growth"]["job_refs"][0][key] = value
    _resealed_refusal(receipt, "growth")


@pytest.mark.parametrize("reply", ["job", "durable"])
def test_synchronous_adlift_report_must_be_the_one_both_gets_serve(reply: str) -> None:
    path = (
        "/api/v1/adlift/incrementality-jobs/ALJ-77"
        if reply == "job" else "/api/v1/adlift/reports/CMP-3001"
    )

    def change(payload: dict[str, Any]) -> None:
        report = payload["reports"][0] if reply == "job" else payload
        report["generated_at"] = "2026-01-01T00:00:00Z"

    class Web(_SyncAdLiftPostWeb):
        changed = 0

        def request(self, method: str, target: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, target, **kwargs))
            if (method, target) == ("GET", path) and self.writes_to("/adlift/"):
                change(resp.payload)
                self.changed += 1
            return resp

    web = Web()
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    check = "job:business_result" if reply == "job" else "job:durable_result"
    _assert_only_journey_fails(receipt, "growth", check)


@pytest.mark.parametrize("status", [False, 0, [], ["succeeded"], {}])
def test_adlift_post_status_of_another_type_is_not_an_asynchronous_reply(status: Any) -> None:
    web = _OneReplyWeb(
        "POST", "/api/v1/adlift/incrementality-jobs", lambda p: p.update(status=status)
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", SYNC_RESULT)


def _store_bound_scope() -> dict[str, Any]:
    scope = fixtures.scope_document()
    scope["journeys"]["operations"]["writes"]["transition"]["body"].update(
        storeId="ST-0412", severity="critical"
    )
    return scope


def test_explicit_store_in_a_transition_needs_its_binding_check() -> None:
    receipt, _, _ = fixtures.run(scope=_store_bound_scope())
    _assert_full(receipt)
    _without_check(receipt["journeys"]["operations"], STORE_BINDING)
    _resealed_refusal(receipt, "operations")


def test_store_binding_check_needs_the_explicit_store_it_compared() -> None:
    receipt, _, _ = fixtures.run(scope=_store_bound_scope())
    operations = receipt["journeys"]["operations"]
    del operations["scope"]["authorized_outcomes"]["transition_body"]["storeId"]
    _resealed_refusal(receipt, "operations")

    receipt, _, _ = fixtures.run()
    _assert_full(receipt)  # no explicit store, no check
    names = {row["name"] for row in receipt["journeys"]["operations"]["checks"]}
    assert STORE_BINDING not in names


@pytest.mark.parametrize("variant", ["sync_post", "store_bound"])
def test_conditional_branches_need_every_check_they_recorded(variant: str) -> None:
    journey_id = {"sync_post": "growth", "store_bound": "operations"}[variant]
    if variant == "sync_post":
        receipt, _, _ = fixtures.run(_SyncAdLiftPostWeb())
    else:
        receipt, _, _ = fixtures.run(scope=_store_bound_scope())
    _assert_full(receipt)
    spec, entry = fixtures.bj.JOURNEYS_BY_ID[journey_id], receipt["journeys"][journey_id]
    recorded = entry["checks"]
    for index, row in enumerate(recorded):
        entry["checks"] = recorded[:index] + recorded[index + 1 :]
        assert fixtures.bj.journey_receipt_problems(spec, entry) == [
            f"journey missing required checks: {[row['name']]}"
        ]


@pytest.mark.parametrize("journey_id", fixtures.bj.JOURNEY_IDS)
def test_receipt_may_not_record_a_check_its_run_never_made(journey_id: str) -> None:
    receipt, _, _ = fixtures.run()
    checks = receipt["journeys"][journey_id]["checks"]
    checks.append(deepcopy(checks[0]))
    _resealed_refusal(receipt, journey_id)


def _created_listing_web(**values: Any) -> _OneReplyWeb:
    return _OneReplyWeb(
        "GET",
        LISTINGS_PATH,
        lambda p: next(row for row in p["listings"] if row["id"] == "L-2030").update(values),
        lambda p: any(row["id"] == "L-2030" for row in p["listings"]),
    )


_ABSENT_IN_INTAKE = {
    "sourceUrl": lambda i: i.update(originalUrl=None),
    "heatZoneId": lambda i: i.update(heatZoneId=None),
    "snapshotId": lambda i: i.update(snapshotId=None),
    "sourceListingId": lambda i: i["parsedFields"].pop("providerListingId"),
    "floor": lambda i: i["parsedFields"].pop("floor"),
}


@pytest.mark.parametrize("field", sorted(_ABSENT_IN_INTAKE))
@pytest.mark.parametrize("value", [None, "", False, 0, 0.0, [], {}, "other"])
def test_absent_source_fact_is_only_null_or_empty_text(field: str, value: Any) -> None:
    web = _created_listing_web(**{field: value})
    web.intake["snapshotId"] = None
    _ABSENT_IN_INTAKE[field](web.intake)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    if value is None or value == "":
        _assert_full(receipt)
    else:
        _assert_only_journey_fails(receipt, "intake", OUTCOME)
    if field in fixtures.bj.INTAKE_TARGET_FIELDS and value not in (None, ""):
        web = fixtures.BusinessWeb()
        web.intake["snapshotId"] = None
        _ABSENT_IN_INTAKE[field](web.intake)
        receipt, _, _ = fixtures.run(web)
        _assert_full(receipt)
        receipt["journeys"]["intake"]["captured"]["intake_target_after"][field] = value
        _resealed_refusal(receipt)


@pytest.mark.parametrize("side", ["intake", "listing"])
def test_source_url_mask_must_be_on_both_records_and_withhold_the_url(side: str) -> None:
    web = _created_listing_web(**(
        {"sourceUrl": None, "sourceUrl_masked": True} if side == "listing" else {}
    ))
    web.intake["originalUrl"] = None
    if side == "intake":
        web.intake["originalUrl_masked"] = True
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", OUTCOME)


def _assert_no_decision_was_made(web: Any, receipt: dict[str, Any]) -> None:
    requests = receipt["journeys"]["intake"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0
    assert not web.writes_to("/network-listings/") and not web.writes_to("/canonical-intakes")


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
@pytest.mark.parametrize("field", ["rent", "floor", "address", "unrelated"])
@pytest.mark.parametrize("cell", [None, "54000", 0, [], [{"normalizedValue": 1}]])
def test_field_that_is_no_cell_blocks_every_decision_before_any_write(
    action: str, field: str, cell: Any
) -> None:
    from modules.external_data.application.assisted_intake import effective_fields

    web = fixtures.BusinessWeb()
    web.intake["parsedFields"][field] = cell
    with pytest.raises(AttributeError):  # the owner cannot read it either
        effective_fields(web.intake["parsedFields"])
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert f"parsedFields.{field}" in receipt["journeys"]["intake"]["first_failure"]["detail"]


@pytest.mark.parametrize(
    "change",
    [
        *(lambda i, v=value: i.update(parsedFields=v) for value in (None, [], "x")),
        lambda i: i.pop("parsedFields"),
        *(lambda i, v=value: i.update(originalUrl=v) for value in (False, 0, [], {})),
        *(lambda i, v=value: i.update(heatZoneId=v) for value in (False, 1)),
        *(lambda i, v=value: i.update(snapshotId=v) for value in (False, [])),
        lambda i: i.update(originalUrl_masked=True),
        lambda i: i.update(originalUrl=None, originalUrl_masked="yes"),
        *(lambda i, v=value: i["parsedFields"].update(floor={"normalizedValue": v})
          for value in (False, [], {}, float("nan"))),
        lambda i: i["parsedFields"].update(providerListingId={"normalizedValue": False}),
        lambda i: i["parsedFields"]["floor"].update(correctedValue=True),
    ],
)
def test_submission_of_the_wrong_shape_blocks_before_any_write(change: Any) -> None:
    web = fixtures.BusinessWeb()
    change(web.intake)
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert "broker.example.invalid" not in json.dumps(receipt)


@pytest.mark.parametrize(
    "action,lost,kept",
    [
        ("create", ("floor",), {"floor": ""}),
        ("create", ("floor", "providerListingId"), {"floor": "", "sourceListingId": ""}),
        ("revise", ("rent",), {"rentPerMonth": "held"}),
        ("revise", ("areaPing",), {"areaPing": "held"}),
        ("revise", ("floor",), {"floor": "held"}),
        ("revise", ("rent", "areaPing", "floor"),
         {"rentPerMonth": "held", "areaPing": "held", "floor": "held"}),
    ],
)
def test_optional_fact_the_intake_does_not_have_follows_the_owner(
    tmp_path: Any, action: str, lost: tuple[str, ...], kept: dict[str, Any]
) -> None:
    web = fixtures.BusinessWeb()
    held = deepcopy(web.listings[0])
    for name in lost:
        del web.intake["parsedFields"][name]
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_full(receipt)

    native = _native_decision(
        tmp_path, action, "same", "snap-b", cells=dict.fromkeys(lost, ...)
    )
    target = native["after"]["matchResult"]["targetListingId"]
    written = native["rows_after"][target]
    for name, value in kept.items():
        double = web.listings[-1 if action == "create" else 0][name]
        assert double == (held[name] if value == "held" else value)
        assert written[name] == (
            native["rows_before"][target][name] if value == "held" else value
        )

    if action == "revise":  # a kept fact that moved is not the owner's outcome
        name = next(iter(kept))
        captured = receipt["journeys"]["intake"]["captured"]
        captured["intake_target_after"][name] = 9 if name != "floor" else "9F"
        _resealed_refusal(receipt)


@pytest.mark.parametrize("field", ["floor", "providerListingId"])
def test_zero_in_an_optional_field_is_stored_as_the_owner_stores_it(
    tmp_path: Any, field: str
) -> None:
    web = fixtures.BusinessWeb()
    web.intake["parsedFields"][field] = {"normalizedValue": 0}
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    native = _native_decision(
        tmp_path, "create", "none", "snap-b", cells={field: {"normalizedValue": 0}}
    )
    row = native["rows_after"][native["after"]["matchResult"]["targetListingId"]]
    name = "floor" if field == "floor" else "sourceListingId"
    assert row[name] == web.listings[-1][name] == ""


@pytest.mark.parametrize("url", [None, ""])
def test_native_create_without_a_url_is_accepted(tmp_path: Any, url: str | None) -> None:
    bj = fixtures.bj
    native = _native_decision(tmp_path, "create", "none", None, url=url)
    row = native["rows_after"][native["after"]["matchResult"]["targetListingId"]]
    assert bj.intake_malformed_fields(native["before"], "create") == []
    source = bj.intake_listing_source("create", native["before"], None)
    assert bj.intake_listing_source_kept(row, source)
    for value in (False, 0, [], "https://other-portal.example.invalid/1"):
        assert not bj.intake_listing_source_kept({**row, "sourceUrl": value}, source)


@pytest.mark.parametrize("action,field", [("revise", "rent"), ("create", "floor"), ("reject", "rent")])
def test_native_owner_cannot_decide_on_a_field_that_is_no_cell(
    tmp_path: Any, action: str, field: str
) -> None:
    with pytest.raises(AttributeError):
        _native_decision(tmp_path, action, "same", "snap-b", cells={field: None})


def test_workflow_history_is_compared_as_served_json() -> None:
    receipt, _, _ = fixtures.run()
    state = receipt["journeys"]["operations"]["after"]["state"]
    before = receipt["journeys"]["operations"]["before"]["state"]
    row = deepcopy(state["issue.workflowRecords"][-1])
    row.update(id="WF-OLD", workflowAuditId="WF-OLD")
    row["submission"] = {**row["submission"], "needEvidence": False}
    before["issue.workflowRecords"] = [row]
    state["issue.workflowRecords"].insert(0, deepcopy(row))
    fixtures.reseal(receipt)
    _assert_full(receipt)
    state["issue.workflowRecords"][0]["submission"]["needEvidence"] = 0
    _resealed_refusal(receipt, "operations")


# A reply must agree with itself; what a write builds on is read first (round 23) --

ADLIFT_JOBS_PATH = "/api/v1/adlift/incrementality-jobs"


@pytest.mark.parametrize("value", [False, None, 0, 1, "true", []])
def test_queued_adlift_reply_that_created_nothing_is_refused(value: Any) -> None:
    web = _OneReplyWeb("POST", ADLIFT_JOBS_PATH, lambda p: p.update(created=value))
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", "write:adlift_job")
    assert f"created={value!r}" in receipt["journeys"]["growth"]["first_failure"]["detail"]


@pytest.mark.parametrize("status", ["queued", "running"])
@pytest.mark.parametrize("created", [{}, {"created": True}])
def test_pending_adlift_reply_is_asynchronous(status: str, created: dict[str, Any]) -> None:
    web = _OneReplyWeb(
        "POST", ADLIFT_JOBS_PATH, lambda p: p.update(status=status, reports=None, **created)
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_full(receipt)
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    assert (ref["post_mode"], ref["post_status"]) == ("asynchronous", status)


@pytest.mark.parametrize(
    "status", ["invalid", "", " queued", "Succeeded", "partial", "failed", "cancelled", None, ...]
)
@pytest.mark.parametrize("base", [fixtures.BusinessWeb, _SyncAdLiftPostWeb])
def test_adlift_reply_of_no_known_status_is_neither_mode(base: Any, status: Any) -> None:
    class Web(base):  # type: ignore[valid-type, misc]
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (method, path) == ("POST", ADLIFT_JOBS_PATH) and resp.status == 202:
                resp.payload["status"] = status
                if status is ...:
                    del resp.payload["status"]
            return resp

    receipt, _, _ = fixtures.run(Web())
    _assert_only_journey_fails(receipt, "growth", SYNC_RESULT)
    assert receipt["journeys"]["growth"]["job_refs"] == []


@pytest.mark.parametrize("status", ["queued", "running"])
@pytest.mark.parametrize("reports", ["served", []])
def test_pending_adlift_reply_may_not_carry_a_report(status: str, reports: Any) -> None:
    class Web(_SyncAdLiftPostWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (method, path) == ("POST", ADLIFT_JOBS_PATH) and resp.status == 202:
                resp.payload["status"] = status
                if reports != "served":
                    resp.payload["reports"] = reports
            return resp

    receipt, _, _ = fixtures.run(Web())
    _assert_only_journey_fails(receipt, "growth", SYNC_RESULT)


def test_succeeded_adlift_reply_needs_its_report() -> None:
    web = _OneReplyWeb("POST", ADLIFT_JOBS_PATH, lambda p: p.update(status="succeeded"))
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", SYNC_RESULT)


@pytest.mark.parametrize("base", [fixtures.BusinessWeb, _SyncAdLiftPostWeb])
@pytest.mark.parametrize("status", ["invalid", "other_mode", None, True, ["queued"], "lost"])
def test_adlift_receipt_keeps_the_status_its_mode_came_from(base: Any, status: Any) -> None:
    receipt, _, _ = fixtures.run(base())
    _assert_full(receipt)
    ref = receipt["journeys"]["growth"]["job_refs"][0]
    if status == "lost":
        del ref["post_status"]
    elif status == "other_mode":
        ref["post_status"] = "succeeded" if ref["post_status"] == "queued" else "queued"
    else:
        ref["post_status"] = status
    _resealed_refusal(receipt, "growth")


def test_native_adlift_route_marks_a_replay_the_runner_refuses() -> None:
    from shared.api.idempotency import REPLAY_FIELD, apply_replay_marker

    bj = fixtures.bj
    assert REPLAY_FIELD in bj.FRESH_WRITE_MARKERS
    assert bj.replayed_write_markers(apply_replay_marker({"id": 1}, replayed=False)) == []
    assert bj.replayed_write_markers(apply_replay_marker({"id": 1}, replayed=True)) == [
        f"{REPLAY_FIELD}=True"
    ]
    assert bj.replayed_write_markers({"created": True, "idempotentReplay": False}) == []


_WRITE_REPLIES = [
    ("operations", "/api/v1/operator/store-ops/issues/", "idempotentReplay", "write:transition"),
    ("growth", "/api/v1/priceops/plans/", "idempotent_replay", "write:price_action"),
    ("governance", "/api/v1/operator/governance/decisions", "idempotentReplay", "write:decision"),
    (
        "governance",
        "/api/v1/operator/governance/evidence-package",
        "idempotentReplay",
        "write:export_evidence_package",
    ),
    ("franchise", "/api/v1/operator/shell/franchisee/reports", "idempotentReplay", "write:report"),
]


@pytest.mark.parametrize("journey_id,path,marker,check", _WRITE_REPLIES)
@pytest.mark.parametrize("value", [True, False, None, 0])
def test_write_reply_marked_as_a_replay_is_not_a_fresh_write(
    journey_id: str, path: str, marker: str, check: str, value: Any
) -> None:
    class Web(fixtures.BusinessWeb):
        changed = 0

        def request(self, method: str, target: str, **kwargs: Any) -> fixtures.Resp:
            resp = deepcopy(super().request(method, target, **kwargs))
            if method == "POST" and target.startswith(path) and resp.status < 400:
                resp.payload[marker] = value
                self.changed += 1
            return resp

    web = Web()
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    if value is False:
        _assert_full(receipt)
    else:
        _assert_only_journey_fails(receipt, journey_id, check)


_UNREADABLE = [None, "rows", {}, [None], ["broken"], [{"id": "OLD"}, 1]]


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
@pytest.mark.parametrize("rows", [*_UNREADABLE, ...])
def test_unreadable_intake_audit_trail_blocks_before_any_write(action: str, rows: Any) -> None:
    web = fixtures.BusinessWeb()
    web.intake["auditEvents"] = rows
    if rows is ...:
        del web.intake["auditEvents"]
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert "auditEvents" in receipt["journeys"]["intake"]["first_failure"]["detail"]


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
def test_only_create_needs_the_source_url_to_be_served(action: str) -> None:
    web = fixtures.BusinessWeb()
    del web.intake["originalUrl"]
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    if action != "create":
        _assert_full(receipt)
        return
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert "originalUrl" in receipt["journeys"]["intake"]["first_failure"]["detail"]


@pytest.mark.parametrize("key,value", [("auditEvents", []), ("originalUrl", None)])
def test_empty_trail_and_null_url_are_served_facts(key: str, value: Any) -> None:
    web = fixtures.BusinessWeb()
    web.intake[key] = value
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
def test_heat_zone_the_intake_leaves_out_follows_the_owner(tmp_path: Any, action: str) -> None:
    web = fixtures.BusinessWeb()
    del web.intake["heatZoneId"]
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_full(receipt)
    if action != "create":
        return
    assert web.listings[-1]["heatZoneId"] is None
    native = _native_decision(tmp_path, "create", "none", "snap-b", lost=("heatZoneId",))
    row = native["rows_after"][native["after"]["matchResult"]["targetListingId"]]
    assert "heatZoneId" not in native["before"] and row["heatZoneId"] is None


@pytest.mark.parametrize("key", ["originalUrl", "auditEvents"])
def test_native_owner_cannot_create_without_what_the_runner_requires(
    tmp_path: Any, key: str
) -> None:
    with pytest.raises(KeyError, match=key):
        _native_decision(tmp_path, "create", "none", "snap-b", lost=(key,))


_NO_FLAG = [0, 1, 0.0, 1.0, None, "", "true", []]


@pytest.mark.parametrize("flag", _NO_FLAG)
@pytest.mark.parametrize("where", ["url", "rent", "unrelated"])
@pytest.mark.parametrize("action", ["create", "reject"])
def test_mask_flag_that_is_no_boolean_blocks_before_any_write(
    action: str, where: str, flag: Any
) -> None:
    web = fixtures.BusinessWeb()
    if where == "url":
        web = _created_listing_web(sourceUrl=None, sourceUrl_masked=flag)
        web.intake.update(originalUrl=None, originalUrl_masked=flag)
        name = "originalUrl"
    else:
        web.intake["parsedFields"].setdefault(where, {"normalizedValue": "x"})["masked"] = flag
        name = f"parsedFields.{where}"
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", FIELDS, status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert name in receipt["journeys"]["intake"]["first_failure"]["detail"]
    assert "broker.example.invalid" not in json.dumps(receipt)


@pytest.mark.parametrize("flag", _NO_FLAG)
@pytest.mark.parametrize("held", [True, False, ...])
def test_created_listing_may_not_serve_another_mask_flag(held: Any, flag: Any) -> None:
    web = _created_listing_web(sourceUrl=None, sourceUrl_masked=flag)
    web.intake["originalUrl"] = None
    if held is not ...:
        web.intake["originalUrl_masked"] = held
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", OUTCOME)


@pytest.mark.parametrize("intake", [{}, {"originalUrl_masked": False}])
@pytest.mark.parametrize("listing", [{}, {"sourceUrl_masked": False}])
def test_mask_flag_that_is_false_or_absent_withholds_nothing(
    intake: dict[str, Any], listing: dict[str, Any]
) -> None:
    web = _created_listing_web(**listing)
    web.intake.update(intake)
    web.intake["parsedFields"]["rent"]["masked"] = False
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_full(receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize(
    "change",
    [
        *(lambda row, v=value: row.update(sourceUrl=None, sourceUrl_masked=v) for value in _NO_FLAG),
        lambda row: row.update(sourceUrl_masked=True),
        *(lambda row, v=value: row.update(rentPerMonth=v) for value in (False, [], {})),
        lambda row: row.update(floor=[]),
    ],
)
def test_malformed_target_listing_blocks_before_any_write(action: str, change: Any) -> None:
    web = fixtures.BusinessWeb()
    change(web.listings[0])
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", "read:target_listing_binding", status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)
    assert "broker.example.invalid" not in json.dumps(receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize(
    "change",
    [
        lambda row: row.pop("rentPerMonth"),
        lambda row: row.pop("areaPing"),
        lambda row: row.pop("floor"),
        lambda row: row.update(rentPerMonth="broken"),
        lambda row: row.update(areaPing=None),
        lambda row: row.update(sourceUrl=[]),
        lambda row: row.update(address=[]),
        lambda row: row.update(heatZoneId=123),
    ],
)
def test_target_listing_persistence_contract_blocks_before_any_write(
    action: str, change: Any
) -> None:
    web = fixtures.BusinessWeb()
    change(web.listings[0])
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", "read:target_listing_binding", status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize(
    "change",
    [
        lambda row: row.update(sourceUrl=None, sourceUrl_masked=True),
        lambda row: row.update(brokerCompany=None, brokerCompany_masked=True),
        lambda row: row.update(heatZoneId=None),
        lambda row: row.pop("heatZoneId"),
        lambda row: row.update(address=None),
        lambda row: row.pop("address"),
        lambda row: row.update(floor=""),
    ],
)
def test_target_listing_valid_masks_and_optional_fields_pass(action: str, change: Any) -> None:
    web = fixtures.BusinessWeb()
    change(web.listings[0])
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_full(receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
@pytest.mark.parametrize("evidence", [[None], [""], [{"id": "snap-0"}]])
def test_unreadable_target_evidence_blocks_before_any_write(action: str, evidence: Any) -> None:
    web = fixtures.BusinessWeb()
    web.listings[0]["sourceEvidence"] = evidence
    receipt, _, _ = fixtures.run(web, scope=_intake_scope(action))
    _assert_only_journey_fails(receipt, "intake", "read:target_snapshot_evidence", status="BLOCKED")
    _assert_no_decision_was_made(web, receipt)


_HISTORIES = [
    ("operations", "issue", "workflowRecords", "read:transition_admission"),
    ("operations", "issue", "outcomeReviews", "read:transition_admission"),
    ("operations", "issue", "replyReviews", "read:transition_admission"),
    ("growth", "plan", "approvals", None),
    ("growth", "plan", "status_history", None),
    ("expansion", "scenario", "approvals", "read:operator_solve_binding"),
    ("expansion", "scenario", "status_history", "read:operator_solve_binding"),
    ("governance", "governance", "decisions", "read:governance_history"),
    ("governance", "governance", "auditRows", "read:governance_history"),
    ("franchise", "store", "reports", "read:read_own_store:scope_binding"),
]


@pytest.mark.parametrize("journey_id,record,key,check", _HISTORIES)
@pytest.mark.parametrize("rows", _UNREADABLE)
def test_unreadable_history_blocks_its_journey_before_any_write(
    journey_id: str, record: str, key: str, check: str | None, rows: Any
) -> None:
    web = fixtures.BusinessWeb()
    getattr(web, record)[key] = deepcopy(rows)
    receipt, _, _ = fixtures.run(web)
    entry = receipt["journeys"][journey_id]
    _assert_only_journey_fails(
        receipt, journey_id, check or entry["first_failure"]["check"], status="BLOCKED"
    )
    assert entry["first_failure"]["check"].startswith("read:")
    requests = entry["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize("key", ["workflowRecords", "outcomeReviews", "replyReviews"])
def test_issue_without_a_history_yet_is_admitted(key: str) -> None:
    web = fixtures.BusinessWeb()
    del web.issue[key]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)


@pytest.mark.parametrize(
    "journey_id,path",
    [("operations", "issue.workflowRecords"), ("operations", "issue.outcomeReviews"),
     ("operations", "issue.replyReviews"), ("expansion", "approvals"),
     ("expansion", "status_history"), ("governance", "decisions"),
     ("governance", "auditRows"),
     ("intake", "auditEvents")],
)
@pytest.mark.parametrize("row", [None, "broken"])
def test_receipt_with_an_unreadable_prior_history_is_refused(
    journey_id: str, path: str, row: Any
) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    for side in ("before", "after"):  # consistent on both sides, so only its shape is wrong
        receipt["journeys"][journey_id][side]["state"][path].insert(0, row)
    _resealed_refusal(receipt, journey_id)


# ---------------------------------------------------------------------------
# Review round 24: policy/write replay headers, listing masks/persistence
# contract, pre-decide approvals, post-write history rows, and report_id.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("header_value", ["true", "True", "yes", "", "false, true"])
def test_intake_policy_post_with_replayed_header_is_refused(header_value: str) -> None:
    import email.message

    class ReplayedPolicyWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/canonical-intakes" and resp.status == 201:
                hdrs = email.message.Message()
                hdrs["Idempotency-Replayed"] = header_value
                return fixtures.fixtures.gate._to_response(201, hdrs, json.dumps(resp.payload).encode())
            return resp

    web = ReplayedPolicyWeb()
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
    assert receipt["journeys"]["intake"]["policy_outcome"]["durable"] is False
    assert not any(m == "GET" and p.startswith("/api/v1/canonical-intakes/") for m, p, _ in web.calls)


@pytest.mark.parametrize(
    "marker",
    [{"idempotent_replay": True}, {"idempotentReplay": True}, {"created": False}],
)
def test_intake_policy_post_with_payload_replay_marker_is_refused(marker: dict[str, Any]) -> None:
    web = fixtures.BusinessWeb()
    web.policy_submission.update(marker)
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
    assert receipt["journeys"]["intake"]["policy_outcome"]["durable"] is False


def test_intake_policy_post_with_false_replay_header_and_body_passes() -> None:
    import email.message

    class FreshPolicyWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/canonical-intakes" and resp.status == 201:
                hdrs = email.message.Message()
                hdrs["Idempotency-Replayed"] = "false"
                payload = {**resp.payload, "idempotent_replay": False}
                return fixtures.fixtures.gate._to_response(201, hdrs, json.dumps(payload).encode())
            return resp

    receipt, _, _ = fixtures.run(FreshPolicyWeb())
    _assert_full(receipt)


def test_regular_write_post_with_idempotency_replayed_header_is_refused() -> None:
    import email.message

    class ReplayedAdliftWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == ADLIFT_JOBS_PATH and resp.status == 202:
                hdrs = email.message.Message()
                hdrs["Idempotency-Replayed"] = "true"
                return fixtures.fixtures.gate._to_response(202, hdrs, json.dumps(resp.payload).encode())
            return resp

    receipt, _, _ = fixtures.run(ReplayedAdliftWeb())
    _assert_only_journey_fails(receipt, "growth", "write:adlift_job")


@pytest.mark.parametrize(
    "values",
    [
        {"rentPerMonth_masked": True},
        {"rentPerMonth_masked": 1},
        {"brokerCompany": "Acme", "brokerCompany_masked": True},
        {"brokerCompany": None, "brokerCompany_masked": 0},
    ],
)
def test_created_listing_with_malformed_mask_never_records_after_listing(
    values: dict[str, Any]
) -> None:
    web = _created_listing_web(**values)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    assert receipt["journeys"]["intake"]["captured"]["intake_target_after"] is None
    _assert_only_journey_fails(receipt, "intake", OUTCOME)


@pytest.mark.parametrize(
    "values",
    [
        {"brokerCompany": None, "brokerCompany_masked": True},
        {"rentPerMonth_masked": False},
    ],
)
def test_created_listing_with_valid_mask_flags_passes(values: dict[str, Any]) -> None:
    web = _created_listing_web(**values)
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_full(receipt)


@pytest.mark.parametrize("action", ["revise", "duplicate"])
def test_resealed_target_listing_with_non_numeric_rent_is_refused(action: str) -> None:
    receipt, _, _ = fixtures.run(scope=_intake_scope(action))
    _assert_full(receipt)
    receipt["journeys"]["intake"]["captured"]["intake_target_after"]["rentPerMonth"] = "broken"
    _resealed_refusal(receipt, "intake")


def test_expansion_pre_decide_reused_approval_id_is_refused() -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: p.update(approvals=[{"approval_id": "NP-APP-1"}]),
        lambda p: p["status"] == "pending_approval",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:submit:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


def test_expansion_pending_approval_unreadable_approvals_stops_before_decide() -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: p.update(approvals=[None]),
        lambda p: p["status"] == "pending_approval",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:submit:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


def test_expansion_pending_approval_with_prior_distinct_approval_passes() -> None:
    web = fixtures.BusinessWeb()
    web.scenario["approvals"] = [{"approval_id": "NP-APP-0"}]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)


@pytest.mark.parametrize("fault", ["missing", "non_dict", "reused"])
def test_resealed_expansion_submitted_approvals_must_be_clean_and_distinct(fault: str) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    captured = receipt["journeys"]["expansion"]["captured"]
    if fault == "missing":
        del captured["submitted_approvals"]
    elif fault == "non_dict":
        captured["submitted_approvals"] = [None]
    else:
        captured["submitted_approvals"] = [{"approval_id": captured["approval_id"]}]
    _resealed_refusal(receipt, "expansion")


@pytest.mark.parametrize(
    "journey_id,method,path,when,mutate",
    [
        (
            "expansion",
            "GET",
            SCENARIO_PATH,
            lambda p: p["status"] == "approved",
            lambda p: p["approvals"].append(None),
        ),
        (
            "expansion",
            "GET",
            SCENARIO_PATH,
            lambda p: p["status"] == "approved",
            lambda p: p["status_history"].append(None),
        ),
        (
            "governance",
            "GET",
            "/api/v1/operator/governance/snapshot",
            lambda p: bool(p["decisions"]),
            lambda p: p["decisions"].append(None),
        ),
        (
            "governance",
            "GET",
            "/api/v1/operator/governance/snapshot",
            lambda p: bool(p["auditRows"]),
            lambda p: p["auditRows"].append(None),
        ),
        (
            "governance",
            "GET",
            "/api/v1/audit/evidence/exports",
            lambda p: bool(p["exports"]),
            lambda p: p["exports"].append(None),
        ),
        (
            "governance",
            "GET",
            "/api/v1/operator/governance/evidence-packages",
            lambda p: bool(p["items"]),
            lambda p: p["items"].append(None),
        ),
        (
            "intake",
            "GET",
            "/api/v1/operator/network-listings/intake/LI-6001",
            lambda p: bool(p["auditEvents"]),
            lambda p: p["auditEvents"].append(None),
        ),
        (
            "operations",
            "GET",
            "/api/v1/operator/store-ops/issues/SO-ISS-1001",
            lambda p: p["issue"]["status"] != "new",
            lambda p: p["issue"]["replyReviews"].append(None),
        ),
    ],
)
def test_post_write_readback_with_null_history_row_is_refused(
    journey_id: str, method: str, path: str, when: Any, mutate: Any
) -> None:
    web = _OneReplyWeb(method, path, mutate, when)
    receipt, _, _ = fixtures.run(web)
    assert web.changed >= 1
    _assert_only_journey_fails(
        receipt, journey_id, receipt["journeys"][journey_id]["first_failure"]["check"]
    )


@pytest.mark.parametrize(
    "journey_id,path",
    [
        ("expansion", "approvals"),
        ("expansion", "status_history"),
        ("governance", "decisions"),
        ("governance", "auditRows"),
        ("intake", "auditEvents"),
        ("operations", "issue.replyReviews"),
    ],
)
def test_resealed_after_state_with_null_history_row_is_refused(
    journey_id: str, path: str
) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    receipt["journeys"][journey_id]["after"]["state"][path].append(None)
    _resealed_refusal(receipt, journey_id)


def test_expansion_draft_with_string_status_history_blocks_before_write() -> None:
    web = fixtures.BusinessWeb()
    web.scenario["status_history"] = ["draft"]
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "expansion", "read:operator_solve_binding", status="BLOCKED")
    requests = receipt["journeys"]["expansion"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize(
    "bad_id,expected_check",
    [
        (123, "read:read_adlift_report:report_id"),
        (True, "read:read_adlift_report:report_id"),
        ("   ", "read:read_adlift_report:report_id"),
        ([], "read:read_adlift_report"),
        ({}, "read:read_adlift_report"),
        ("", "read:read_adlift_report"),
    ],
)
def test_growth_non_string_previous_report_id_blocks_before_any_write(
    bad_id: Any, expected_check: str
) -> None:
    web = _OneReplyWeb(
        "GET",
        "/api/v1/adlift/reports/CMP-3001",
        lambda p: p.update(report_id=bad_id),
        lambda p: p.get("report_version") == 1,
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "growth", expected_check, status="BLOCKED")
    requests = receipt["journeys"]["growth"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


# ---------------------------------------------------------------------------
# Review round 25: Expansion solve/submit approvals & status_history,
# Intake explicit replay header + causation_id/reason_code, and Operations
# store_ops_reviews.record_contract + issue/store scope across all histories.
# ---------------------------------------------------------------------------


def test_expansion_solve_readback_reused_approval_id_stops_before_submit_and_decide() -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: p.update(approvals=[{"approval_id": "NP-APP-1"}]),
        lambda p: p["status"] == "solved",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:solve:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/submit")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


def test_expansion_solve_readback_dropped_prior_approval_stops_before_submit() -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: p["approvals"].clear(),
        lambda p: p["status"] == "solved",
    )
    web.scenario["approvals"] = [{"approval_id": "NP-APP-0"}]
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:solve:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/submit")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


@pytest.mark.parametrize("fault", ["missing", "non_dict", "reused", "extra"])
def test_resealed_expansion_solved_approvals_must_match_before_and_stay_distinct(
    fault: str,
) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    captured = receipt["journeys"]["expansion"]["captured"]
    if fault == "missing":
        del captured["solved_approvals"]
    elif fault == "non_dict":
        captured["solved_approvals"] = [None]
    elif fault == "reused":
        captured["solved_approvals"] = [{"approval_id": captured["approval_id"]}]
    else:
        captured["solved_approvals"] = [{"approval_id": "NP-APP-0"}]
    _resealed_refusal(receipt, "expansion")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["status_history"][-1].update(
            actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
        ),
        lambda p: p.update(status_history=[]),
        lambda p: p["status_history"][-1].update(reason="Different approval reason"),
        lambda p: p["status_history"][-1].update(occurred_at="2026-10-08T01:02:03Z"),
        lambda p: p["status_history"][-1].update(from_status="solved"),
        lambda p: p["status_history"][-1].update(correlation_id=""),
    ],
)
def test_expansion_approved_status_history_contradiction_is_refused(mutate: Any) -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        mutate,
        lambda p: p["status"] == "approved",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed >= 1
    _assert_only_journey_fails(receipt, "expansion", "readback:written_record_identity")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda h: h.clear(),
        lambda h: h[-1].update(actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])),
        lambda h: h[-1].update(reason="Different approval reason"),
        lambda h: h[-1].update(occurred_at="2026-10-08T01:02:03Z"),
        lambda h: h[-1].update(from_status="solved"),
        lambda h: h[-1].update(correlation_id=""),
    ],
)
def test_resealed_expansion_approved_status_history_must_match_approval(mutate: Any) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    mutate(receipt["journeys"]["expansion"]["after"]["state"]["status_history"])
    _resealed_refusal(receipt, "expansion")


def test_expansion_status_history_uses_scenario_correlation_distinct_from_http_write() -> None:
    web = fixtures.BusinessWeb()
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    expansion = receipt["journeys"]["expansion"]
    history = expansion["after"]["state"]["status_history"]
    assert history[-1]["correlation_id"] == web.scenario["correlation_id"]
    assert history[-1]["correlation_id"] != expansion["correlation_ids"]["decide"]


def test_intake_policy_post_with_cleared_headers_is_refused() -> None:
    class ClearedHeadersPolicyWeb(fixtures.BusinessWeb):
        changed = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            resp = super().request(method, path, **kwargs)
            if method == "POST" and path == "/api/v1/canonical-intakes" and resp.status == 201:
                resp.headers.clear()
                self.changed += 1
            return resp

    web = ClearedHeadersPolicyWeb()
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
    policy_outcome = receipt["journeys"]["intake"]["policy_outcome"]
    assert policy_outcome["durable"] is False
    assert policy_outcome["idempotency_replayed"] is None
    assert not any(m == "GET" and p.startswith("/api/v1/canonical-intakes/") for m, p, _ in web.calls)


@pytest.mark.parametrize("bad_flag", [..., None, True, "false"])
def test_resealed_intake_policy_requires_explicit_false_replay_header(bad_flag: Any) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    policy_outcome = receipt["journeys"]["intake"]["policy_outcome"]
    if bad_flag is ...:
        del policy_outcome["idempotency_replayed"]
    else:
        policy_outcome["idempotency_replayed"] = bad_flag
    _resealed_refusal(receipt, "intake")


@pytest.mark.parametrize(
    "fault",
    [
        "start_uses_audit_event_id",
        "start_missing_causation_id",
        "start_wrong_causation_id",
        "submit_has_causation_id",
        "identity_missing_causation_id",
        "policy_reuses_start_causation_id",
        "quarantine_retrieval_approved_reason",
        "quarantine_legacy_source_blocked_reason",
        "quarantine_missing_reason_code",
        "quarantine_unknown_reason_for_source_blocked",
        "start_has_reason_code",
    ],
)
@pytest.mark.parametrize("resealed", [False, True], ids=["served", "resealed"])
def test_intake_policy_trail_checks_causation_and_reason_code(
    fault: str, resealed: bool
) -> None:
    web = fixtures.BusinessWeb()

    def apply_fault(items: list[dict[str, Any]], submission: dict[str, Any]) -> None:
        if fault == "start_uses_audit_event_id":
            items[1]["causation_id"] = submission["audit_event_id"]
        elif fault == "start_missing_causation_id":
            items[1]["causation_id"] = None
        elif fault == "start_wrong_causation_id":
            items[1]["causation_id"] = str(uuid4())
        elif fault == "submit_has_causation_id":
            items[0]["causation_id"] = submission["outbox_event_id"]
        elif fault == "identity_missing_causation_id":
            items[2]["causation_id"] = None
        elif fault == "policy_reuses_start_causation_id":
            items[3]["causation_id"] = items[1]["causation_id"]
        elif fault == "quarantine_retrieval_approved_reason":
            items[-1]["reason_code"] = "RETRIEVAL_APPROVED"
        elif fault == "quarantine_legacy_source_blocked_reason":
            items[-1]["reason_code"] = "SOURCE_BLOCKED"
        elif fault == "quarantine_missing_reason_code":
            items[-1]["reason_code"] = None
        elif fault == "quarantine_unknown_reason_for_source_blocked":
            items[-1]["reason_code"] = "SOURCE_POLICY_UNKNOWN"
        else:
            items[1]["reason_code"] = "SOURCE_ACCESS_BLOCKED"

    if not resealed:
        apply_fault(web.policy_intake["processing_history"]["items"], web.policy_submission)
        receipt, _, _ = fixtures.run(web)
        _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
        assert receipt["journeys"]["intake"]["policy_outcome"]["durable"] is False
        return
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    policy_outcome = receipt["journeys"]["intake"]["policy_outcome"]
    apply_fault(policy_outcome["transitions"], policy_outcome["submission"])
    _resealed_refusal(receipt, "intake")


def test_intake_policy_unknown_rejects_source_access_blocked_reason_code() -> None:
    web = fixtures.BusinessWeb()
    web.policy_intake["source_info"]["recorded_policy_state"] = "POLICY_UNKNOWN"
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "intake", "policy:blocked_source_rejected")
    assert receipt["journeys"]["intake"]["policy_outcome"]["durable"] is False


def test_native_policy_quarantine_reason_codes_match_rules_module() -> None:
    import inspect
    import re

    from modules.listing.application import native_intake_source_policy_rules

    source = inspect.getsource(native_intake_source_policy_rules.evaluate_native_source_policy)
    observed: dict[str, set[str]] = {"SOURCE_BLOCKED": set(), "POLICY_UNKNOWN": set()}
    for policy_state, reason_code in re.findall(
        r'decision\("QUARANTINED",\s*"([^"]+)",\s*"([^"]+)"\)', source
    ):
        observed.setdefault(policy_state, set()).add(reason_code)
    assert {
        key: set(values)
        for key, values in fixtures.bj.NATIVE_POLICY_QUARANTINE_REASON_CODES.items()
    } == observed


def _valid_store_ops_review_record(
    history_key: str, *, issue_id: str = "SO-ISS-1001", store_id: str = "ST-0412"
) -> dict[str, Any]:
    record_id = f"AUD-PRIOR-{history_key}"
    base: dict[str, Any] = {
        "id": record_id,
        "issueId": issue_id,
        "storeId": store_id,
        "actorSubjectId": fixtures.account_id(fixtures.ACTORS["operations"]["primary"]),
        "actorName": "營運主管",
        "actorRoleId": "opsLead",
        "actorEvidence": "authenticated_principal",
        "recordedAt": fixtures.NOW,
        "correlationId": f"corr-prior-{history_key}",
        "workflowAuditId": record_id,
        "auditEventId": f"evt-prior-{history_key}",
        "sourceIssueUpdatedAt": fixtures.NOW,
        "evidenceIds": [],
    }
    if history_key == "replyReviews":
        return {
            **base,
            "deliveryStatus": "not_sent",
            "submission": {
                "channel": "google",
                "decision": "approve",
                "draftReply": "感謝回饋，我們已安排清潔人員複檢。",
                "reviewerNote": None,
                "publishAfterApproval": False,
            },
        }
    if history_key == "outcomeReviews":
        return {
            **base,
            "submission": {
                "outcome": "effective",
                "impactSummary": "完成門市巡檢與複查。",
                "evidenceSummary": "無待補件。",
                "closeIssue": False,
                "followUpTarget": None,
                "followUpAction": None,
            },
        }
    return {
        **base,
        "action": "assign",
        "assigneeIdentityStatus": "not_verified",
        "submission": {
            "ownerRoleId": "storeOps",
            "ownerName": "門市店長",
            "slaDueAt": fixtures.NOW,
            "handoffNote": "指派門市主責跟進。",
        },
    }


def _mutate_invalid_store_ops_row(history_key: str, fault: str) -> dict[str, Any]:
    if fault == "cross_issue_and_store":
        return {"issueId": "other", "storeId": "ST-0999"}
    row = _valid_store_ops_review_record(history_key)
    if fault == "wrong_issue":
        row["issueId"] = "other"
    elif fault == "wrong_store":
        row["storeId"] = "ST-0999"
    elif fault == "wrong_contract":
        if history_key in {"replyReviews", "outcomeReviews"}:
            row["action"] = "triage"
        else:
            row["action"] = "unknown"
    elif fault == "mismatched_workflow_audit_id":
        row["workflowAuditId"] = "AUD-OTHER"
    elif fault == "naive_recorded_at":
        row["recordedAt"] = "2026-10-07T09:00:00"
    elif fault == "mismatched_actor_evidence":
        row["actorEvidence"] = "caller_supplied"
    elif fault == "extra_field":
        row["extraField"] = True
    return row


@pytest.mark.parametrize("history_key", ["replyReviews", "outcomeReviews", "workflowRecords"])
@pytest.mark.parametrize(
    "fault",
    [
        "cross_issue_and_store",
        "wrong_issue",
        "wrong_store",
        "wrong_contract",
        "mismatched_workflow_audit_id",
        "naive_recorded_at",
        "mismatched_actor_evidence",
        "extra_field",
    ],
)
def test_operations_invalid_or_cross_scope_prior_history_blocks_before_write(
    history_key: str, fault: str
) -> None:
    web = fixtures.BusinessWeb()
    web.issue[history_key] = [_mutate_invalid_store_ops_row(history_key, fault)]
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(
        receipt, "operations", "read:transition_admission", status="BLOCKED"
    )
    requests = receipt["journeys"]["operations"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize("history_key", ["replyReviews", "outcomeReviews", "workflowRecords"])
@pytest.mark.parametrize("fault", ["cross_issue_and_store", "wrong_issue", "wrong_store", "wrong_contract"])
def test_resealed_operations_invalid_or_cross_scope_history_is_refused(
    history_key: str, fault: str
) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    bad = _mutate_invalid_store_ops_row(history_key, fault)
    ops = receipt["journeys"]["operations"]
    ops["before"]["state"][f"issue.{history_key}"].insert(0, deepcopy(bad))
    ops["after"]["state"][f"issue.{history_key}"].insert(0, deepcopy(bad))
    _resealed_refusal(receipt, "operations")


def test_operations_valid_contract_prior_histories_pass_runner_and_gate() -> None:
    from modules.opsboard.domain.store_ops_reviews import record_contract

    web = fixtures.BusinessWeb()
    for history_key in ("replyReviews", "outcomeReviews", "workflowRecords"):
        row = _valid_store_ops_review_record(history_key)
        model_cls, _ = record_contract(history_key, row)
        model_cls.model_validate(row)
        web.issue[history_key] = [row]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)


def test_store_ops_review_contracts_match_domain_models() -> None:
    from modules.opsboard.domain import store_ops_reviews as sor

    assert set(sor.WORKFLOW_RECORD_TYPES) == set(fixtures.bj.STORE_OPS_WORKFLOW_FIXED_FIELDS)
    base_fields = set(sor._ReviewRecord.model_fields) | {"submission"}
    assert set(fixtures.bj.STORE_OPS_REVIEW_BASE_FIELDS) == base_fields
    assert (
        set(fixtures.bj.STORE_OPS_REPLY_REVIEW_SUBMISSION_FIELDS)
        == set(sor.ReplyReviewSubmission.model_fields)
    )
    assert (
        set(fixtures.bj.STORE_OPS_CAMERA_PURPOSE_SUBMISSION_FIELDS)
        == set(sor.CameraPurposeSubmission.model_fields)
    )
    assert (
        set(fixtures.bj.STORE_OPS_SUBMISSION_ALLOWED_FIELDS["outcome"])
        == set(sor.OutcomeSubmission.model_fields)
    )
    for action, model_cls in sor.WORKFLOW_RECORD_TYPES.items():
        fixed = set(model_cls.model_fields) - base_fields - {"action"}
        assert set(fixtures.bj.STORE_OPS_WORKFLOW_FIXED_FIELDS[action]) == fixed
        for field_name, expected in fixtures.bj.STORE_OPS_WORKFLOW_FIXED_FIELDS[action].items():
            assert model_cls.model_fields[field_name].default == expected


# ---------------------------------------------------------------------------
# Review round 26: Expansion solve/submit/approved status_history binding
# ---------------------------------------------------------------------------


def _netplan_transition_row(
    payload: dict[str, Any], from_status: str, to_status: str
) -> dict[str, Any]:
    return next(
        row
        for row in payload["status_history"]
        if row["from_status"] == from_status and row["to_status"] == to_status
    )


@pytest.mark.parametrize(
    "case_id,mutate",
    [
        (
            "submit_actor_denied",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
            ),
        ),
        (
            "submit_reason_other",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                reason="Other submit reason"
            ),
        ),
        (
            "solve_actor_denied",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
            ),
        ),
        (
            "solve_reason_other",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                reason="Other solve reason"
            ),
        ),
        (
            "submit_correlation_other",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                correlation_id="corr-other"
            ),
        ),
        (
            "scenario_correlation_other",
            lambda p: p.update(correlation_id="corr-other"),
        ),
    ],
)
def test_expansion_submit_readback_status_history_tampering_stops_before_decide(
    case_id: str, mutate: Any
) -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        mutate,
        lambda p: p["status"] == "pending_approval",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1, case_id
    _assert_only_journey_fails(receipt, "expansion", "write:submit:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


@pytest.mark.parametrize(
    "case_id,mutate",
    [
        (
            "submit_actor_denied",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
            ),
        ),
        (
            "submit_reason_other",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                reason="Other submit reason"
            ),
        ),
        (
            "solve_actor_denied",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
            ),
        ),
        (
            "solve_reason_other",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                reason="Other solve reason"
            ),
        ),
        (
            "solve_occurred_at_changed",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                occurred_at="2026-10-01T00:00:00Z"
            ),
        ),
        (
            "submit_correlation_other",
            lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
                correlation_id="corr-other"
            ),
        ),
        (
            "approve_correlation_other",
            lambda p: _netplan_transition_row(p, "pending_approval", "approved").update(
                correlation_id="corr-other"
            ),
        ),
        (
            "solve_correlation_other",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                correlation_id="corr-other"
            ),
        ),
        (
            "scenario_correlation_other",
            lambda p: p.update(correlation_id="corr-other"),
        ),
    ],
)
def test_expansion_final_readback_prior_transition_tampering_is_refused(
    case_id: str, mutate: Any
) -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        mutate,
        lambda p: p["status"] == "approved",
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed >= 1, case_id
    _assert_only_journey_fails(receipt, "expansion", "readback:written_record_identity")


def test_expansion_consistent_submit_actor_denied_across_submit_and_final_fails_before_decide() -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
            actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
        ),
        lambda p: p["status"] in {"pending_approval", "approved"},
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1
    _assert_only_journey_fails(receipt, "expansion", "write:submit:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


@pytest.mark.parametrize(
    "case_id,mutate",
    [
        (
            "solve_actor_denied",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                actor=fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])
            ),
        ),
        (
            "solve_reason_other",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                reason="Other solve reason"
            ),
        ),
        (
            "solve_correlation_other",
            lambda p: _netplan_transition_row(p, "draft", "solved").update(
                correlation_id="corr-other"
            ),
        ),
        (
            "scenario_correlation_other",
            lambda p: p.update(correlation_id="corr-other"),
        ),
    ],
)
def test_expansion_consistent_solve_forgery_across_all_readbacks_fails_before_submit_and_decide(
    case_id: str, mutate: Any
) -> None:
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        mutate,
        lambda p: p["status"] in {"solved", "pending_approval", "approved"},
    )
    receipt, _, _ = fixtures.run(web)
    assert web.changed == 1, case_id
    _assert_only_journey_fails(receipt, "expansion", "write:solve:fresh_projection")
    assert not web.writes_to(f"{SCENARIO_PATH}/submit")
    assert not web.writes_to(f"{SCENARIO_PATH}/decide")


@pytest.mark.parametrize("bad_corr", ["", "   ", None])
def test_expansion_missing_draft_correlation_id_blocks_before_write(bad_corr: Any) -> None:
    web = fixtures.BusinessWeb()
    if bad_corr is None:
        web.scenario.pop("correlation_id", None)
    else:
        web.scenario["correlation_id"] = bad_corr
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(receipt, "expansion", "read:operator_solve_binding", status="BLOCKED")
    requests = receipt["journeys"]["expansion"]["requests"]
    assert requests["business_writes"] == requests["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize(
    "fault",
    [
        "missing_solved_history",
        "null_solved_history",
        "truncated_solved_history",
        "missing_submitted_history",
        "null_submitted_history",
        "truncated_submitted_history",
        "consistent_solve_actor_denied",
        "consistent_solve_reason_other",
        "consistent_solve_time_other",
        "consistent_solve_corr_other",
        "consistent_submit_actor_denied",
        "consistent_submit_reason_other",
        "consistent_submit_corr_other",
        "approve_corr_other",
        "drift_solved_vs_submitted",
        "drift_submitted_vs_after",
        "before_correlation_other",
        "after_correlation_other",
    ],
)
def test_resealed_expansion_status_history_shared_validator_refuses_all_forgeries(
    fault: str,
) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    exp = receipt["journeys"]["expansion"]
    captured = exp["captured"]
    solved_hist = captured["solved_history"]
    submitted_hist = captured["submitted_history"]
    after_hist = exp["after"]["state"]["status_history"]
    denied_actor = fixtures.account_id(fixtures.ACTORS["expansion"]["denied"])

    if fault == "missing_solved_history":
        del captured["solved_history"]
    elif fault == "null_solved_history":
        captured["solved_history"] = [None]
    elif fault == "truncated_solved_history":
        captured["solved_history"] = []
    elif fault == "missing_submitted_history":
        del captured["submitted_history"]
    elif fault == "null_submitted_history":
        captured["submitted_history"] = [None]
    elif fault == "truncated_submitted_history":
        captured["submitted_history"] = solved_hist
    elif fault == "consistent_solve_actor_denied":
        for hist in (solved_hist, submitted_hist, after_hist):
            hist[0]["actor"] = denied_actor
    elif fault == "consistent_solve_reason_other":
        for hist in (solved_hist, submitted_hist, after_hist):
            hist[0]["reason"] = "Other solve reason"
    elif fault == "consistent_solve_time_other":
        for hist in (solved_hist, submitted_hist, after_hist):
            hist[0]["occurred_at"] = "2026-10-01T00:00:00Z"
    elif fault == "consistent_solve_corr_other":
        for hist in (solved_hist, submitted_hist, after_hist):
            hist[0]["correlation_id"] = "corr-other"
    elif fault == "consistent_submit_actor_denied":
        for hist in (submitted_hist, after_hist):
            hist[1]["actor"] = denied_actor
    elif fault == "consistent_submit_reason_other":
        for hist in (submitted_hist, after_hist):
            hist[1]["reason"] = "Other submit reason"
    elif fault == "consistent_submit_corr_other":
        for hist in (submitted_hist, after_hist):
            hist[1]["correlation_id"] = "corr-other"
    elif fault == "approve_corr_other":
        after_hist[2]["correlation_id"] = "corr-other"
    elif fault == "drift_solved_vs_submitted":
        submitted_hist[0]["reason"] = "Drifted solve reason"
        after_hist[0]["reason"] = "Drifted solve reason"
    elif fault == "drift_submitted_vs_after":
        after_hist[1]["reason"] = "Drifted submit reason"
    elif fault == "before_correlation_other":
        exp["before"]["state"]["correlation_id"] = "corr-other"
    else:
        exp["after"]["state"]["correlation_id"] = "corr-other"

    _resealed_refusal(receipt, "expansion")


def test_expansion_explicit_submit_reason_passes_and_default_fallback_cannot_substitute() -> None:
    scope = fixtures.scope_document()
    custom_reason = "Approved Q4 network expansion submission"
    scope["journeys"]["expansion"]["writes"]["submit"] = {
        "action": "submit",
        "body": {"reason": custom_reason},
    }
    receipt, _, _ = fixtures.run(scope=scope)
    _assert_full(receipt)
    submit_row = receipt["journeys"]["expansion"]["after"]["state"]["status_history"][1]
    assert submit_row["reason"] == custom_reason

    # If the server silently stores the default reason when a custom reason was
    # authorized, both runner and gate refuse it.
    web = _OneReplyWeb(
        "GET",
        SCENARIO_PATH,
        lambda p: _netplan_transition_row(p, "solved", "pending_approval").update(
            reason=fixtures.bj.NETPLAN_SUBMIT_DEFAULT_REASON
        ),
        lambda p: p["status"] == "pending_approval",
    )
    bad_receipt, _, _ = fixtures.run(web, scope=scope)
    _assert_only_journey_fails(bad_receipt, "expansion", "write:submit:fresh_projection")


def test_raw_unsealed_historical_two_passed_receipt_cannot_pass_full_or_dev_admin_gate() -> None:
    # Mirrors the unsealed #1891 shape (no summary, no command, no receipt_digest,
    # only operations/franchise passed=True) without reading any external file.
    raw_historical = {
        "flag": "SIMULATED",
        "evidence_class": "SIMULATED",
        "executed_at": "2026-12-09T13:07:42.829222+00:00",
        "journeys": {
            "operations": {"passed": True},
            "growth": {},
            "expansion": {},
            "governance": {},
            "franchise": {"passed": True},
            "intake": {},
        },
    }
    assert fixtures.failing_checks(raw_historical)
    full_report = fixtures.gate_report(raw_historical)
    assert full_report["full_acceptance"]["status"] == "BLOCKED"
    assert full_report["full_acceptance"]["status"] != "PASSED"
    assert full_report["release_profile"]["full_product_acceptance_claimed"] is False

    dev_admin_report = fixtures.gate_report(raw_historical, release_profile="dev-admin")
    assert dev_admin_report["full_acceptance"]["status"] == "NOT_ADMITTED"
    assert dev_admin_report["full_acceptance"]["status"] != "PASSED"
    assert dev_admin_report["release_profile"]["full_product_acceptance_claimed"] is False


def test_simulated_invitation_provenance_cannot_stand_in_a_live_receipt() -> None:
    receipt, _, _ = fixtures.run_simulated(selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "PASSED"
    assert all(
        entry["status"] == "VERIFIED" and entry["evidence_class"] == "SIMULATED"
        for entry in receipt["journeys"]["operations"]["actor"]["invitation_provenance"].values()
    )

    # Even if a resealed receipt relabels evidence_class to LIVE, SIMULATED
    # actor.invitation_provenance entries must still be rejected per journey.
    forged, _, _ = fixtures.run()
    forged["journeys"]["operations"]["actor"]["invitation_provenance"] = deepcopy(
        receipt["journeys"]["operations"]["actor"]["invitation_provenance"]
    )
    fixtures.reseal(forged)
    assert fixtures.failing_checks(forged) == {"business_journey:operations"}
    forged_report = fixtures.gate_report(forged)
    assert forged_report["full_acceptance"]["status"] == "BLOCKED"
    assert forged_report["release_profile"]["full_product_acceptance_claimed"] is False


def test_decision_only_governance_receipt_is_rejected_by_gate() -> None:
    receipt, _, _ = fixtures.run()
    gov = receipt["journeys"]["governance"]
    gov["actor"]["subjects"].pop("exporter")
    gov["actor"]["account_ids"].pop("exporter")
    gov["actor"]["verified_business_roles"].pop("exporter")
    gov["actor"]["verified_grants"].pop("exporter")
    gov["scope"]["actors"].pop("exporter")
    gov["scope"]["account_ids"].pop("exporter")
    gov["scope"]["records"].pop("evidence_decision_id")
    gov["scope"]["foreign_records"].pop("evidence_decision_id")
    gov["scope"]["authorized_actions"].pop("export_evidence_package")
    gov["scope"]["authorized_outcomes"].pop("governance_export")
    gov["captured"].pop("evidence_export_id")
    gov["captured"].pop("evidence_export_audit_event_id")
    gov["captured"].pop("evidence_export_artifact_sha256")
    gov["captured"].pop("evidence_export_record_hash")
    gov["captured"].pop("exporter_read")
    gov["captured"].pop("exporter_readback")
    gov["correlation_ids"].pop("export_evidence_package")
    gov["write_readbacks"].pop("export_evidence_package")
    gov["audit_refs"] = [ref for ref in gov["audit_refs"] if ref["write"] == "decision"]
    gov["negative_probes"].pop("decision_role_export_denied")
    gov["negative_probes"].pop("cross_tenant_export_denied")
    fixtures.reseal(receipt)
    assert fixtures.failing_checks(receipt) == {"business_journey:governance"}
    report = fixtures.gate_report(receipt)
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "evidence_export_id",
        "evidence_export_audit_event_id",
        "evidence_export_source_digest",
        "evidence_export_bundle_checksum",
        "evidence_export_artifact_sha256",
        "evidence_export_record_hash",
        "exporter_read",
        "exporter_readback",
        "export_decision_id",
        "export_reason",
        "export_classification",
        "export_masked",
        "export_id",
        "export_audit_ref",
        "export_audit_sha256",
        "decision_role_export_denied",
        "cross_tenant_export_denied",
        "governance_export_outcome",
        "decision_refusal_proof_missing",
        "decision_refusal_outcome_allow",
        "decision_refusal_export_audit_nonzero",
        "decision_refusal_authz_event_reused",
        "decision_refusal_ledger_match_nonzero",
        "decision_refusal_ledger_digest_changed",
        "decision_refusal_ledger_status_403",
        "decision_refusal_canonical_foreign_audit_missing",
        "decision_refusal_legacy_foreign_audit_missing",
        "decision_refusal_canonical_foreign_audit_export_nonzero",
        "decision_refusal_legacy_foreign_audit_export_nonzero",
        "decision_refusal_canonical_foreign_audit_allow_nonzero",
        "decision_refusal_canonical_foreign_audit_status_403",
        "decision_refusal_legacy_foreign_audit_status_500",
        "decision_refusal_canonical_foreign_audit_wrong_corr",
        "decision_refusal_legacy_foreign_audit_wrong_corr",
        "decision_refusal_canonical_foreign_audit_wrong_tenant",
        "decision_refusal_exporter_exports_status_403",
        "decision_refusal_operator_packages_status_403",
        "cross_refusal_proof_missing",
        "cross_refusal_decision_id_altered",
        "cross_refusal_export_audit_nonzero",
        "cross_refusal_correlation_reused",
        "cross_refusal_home_ledger_match_nonzero",
        "cross_refusal_foreign_ledger_match_nonzero",
        "cross_refusal_foreign_ledger_digest_changed",
        "cross_refusal_foreign_audit_export_nonzero",
        "cross_refusal_foreign_audit_status_403",
        "cross_refusal_foreign_exports_status_403",
        "cross_refusal_foreign_operator_packages_status_403",
        "cross_refusal_status_422",
        "cross_refusal_version_mismatch",
        "cross_refusal_period_outside_foreign",
        "cross_refusal_has_doc_sha256_true",
        "foreign_exporter_read_period_missing",
        "exporter_readback_home_ledger_count_mismatch",
        "exporter_readback_foreign_ledger_digest_changed",
        "operator_packages_status_403",
        "operator_packages_reason_tampered",
        "after_exports_foreign_tenant_id",
        "after_exports_foreign_tenantId",
        "after_op_packages_foreign_tenant_id",
        "after_op_packages_foreign_tenantId",
        "before_and_after_exports_foreign_tenant_id",
        "before_and_after_op_packages_foreign_tenantId",
        "foreign_exports_home_tenant_id",
        "foreign_op_packages_home_tenantId",
        "exporter_read_coverage_missing",
        "exporter_read_coverage_complete_false",
        "exporter_read_coverage_confidential",
        "exporter_read_coverage_restricted",
        "exporter_read_coverage_candidate_restricted",
        "exporter_read_coverage_axes_nonempty",
        "exporter_read_coverage_missing_subkey",
        "foreign_exporter_read_coverage_missing",
        "foreign_exporter_read_coverage_complete_false",
        "decision_refusal_canonical_coverage_missing",
        "decision_refusal_canonical_covers_classifications_false",
        "decision_refusal_canonical_covers_candidates_false",
        "decision_refusal_canonical_confidential_complete_true",
        "decision_refusal_legacy_coverage_missing",
        "decision_refusal_legacy_coverage_complete_false",
        "cross_refusal_home_coverage_missing",
        "cross_refusal_home_coverage_complete_false",
        "cross_refusal_foreign_coverage_missing",
        "cross_refusal_foreign_coverage_complete_false",
        "exporter_readback_home_coverage_missing",
        "exporter_readback_home_coverage_complete_false",
        "exporter_readback_foreign_coverage_missing",
        "operator_packages_audit_event_id_missing",
        "operator_packages_audit_event_id_mismatch",
        "export_audit_event_id_mismatch",
        "exporter_readback_foreign_coverage_complete_false",
        "decision_refusal_exporter_exports_missing",
        "decision_refusal_operator_packages_missing",
        "cross_refusal_exporter_exports_missing",
        "cross_refusal_operator_packages_missing",
        "cross_refusal_foreign_exports_missing",
        "cross_refusal_foreign_operator_packages_missing",
        "decision_refusal_exporter_exports_none",
        "cross_refusal_foreign_operator_packages_none",
        "decision_refusal_exporter_exports_count_mismatch",
        "cross_refusal_foreign_exports_count_mismatch",
        "cross_refusal_exporter_exports_foreign_decision",
        "cross_refusal_operator_packages_foreign_decision",
        "operator_packages_source_digest_missing",
        "operator_packages_source_digest_mismatch",
        "operator_packages_bundle_checksum_mismatch",
        "exporter_readback_foreign_exports_missing",
        "exporter_readback_foreign_exports_none",
        "exporter_readback_foreign_exports_status_403",
        "exporter_readback_foreign_exports_count_mismatch",
        "exporter_readback_foreign_operator_packages_missing",
        "exporter_readback_foreign_operator_packages_none",
        "exporter_readback_foreign_operator_packages_status_403",
        "exporter_readback_foreign_operator_packages_count_mismatch",
        "export_audit_source_digest_mismatch",
        "export_audit_bundle_checksum_mismatch",
        "export_audit_source_digest_missing",
        "export_audit_bundle_checksum_missing",
        "foreign_exports_correlation_reused",
        "foreign_operator_packages_correlation_reused",
        "readback_operator_packages_correlation_reused",
    ],
)
def test_resealed_governance_export_evidence_tampering_is_blocked(fault: str) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    gov = receipt["journeys"]["governance"]
    if fault in {
        "evidence_export_id",
        "evidence_export_audit_event_id",
        "evidence_export_source_digest",
        "evidence_export_bundle_checksum",
        "evidence_export_artifact_sha256",
        "evidence_export_record_hash",
        "exporter_read",
        "exporter_readback",
    }:
        gov["captured"].pop(fault)
    elif fault == "export_decision_id":
        gov["captured"]["exporter_readback"]["exports"][0]["decision_id"] = "other-decision"
    elif fault == "export_reason":
        gov["captured"]["exporter_readback"]["exports"][0]["reason"] = "tampered"
    elif fault == "export_classification":
        gov["captured"]["exporter_readback"]["exports"][0]["classification"] = "public"
    elif fault == "export_masked":
        gov["captured"]["exporter_readback"]["exports"][0]["masked"] = False
    elif fault == "export_id":
        gov["captured"]["exporter_readback"]["exports"][0]["export_id"] = "EVD-OTHER"
    elif fault == "export_audit_ref":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref["entity"] = "audit-evidence/unrelated"
    elif fault == "export_audit_sha256":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref["artifact_sha256"] = "0" * 64
    elif fault == "export_audit_source_digest_mismatch":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref["source_digest"] = "0" * 64
    elif fault == "export_audit_bundle_checksum_mismatch":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref["bundle_checksum"] = "0" * 64
    elif fault == "export_audit_source_digest_missing":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref.pop("source_digest", None)
    elif fault == "export_audit_bundle_checksum_missing":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref.pop("bundle_checksum", None)
    elif fault == "foreign_exports_correlation_reused":
        gov["captured"]["exporter_readback"]["foreign_exports_correlation_id"] = gov[
            "captured"
        ]["foreign_exporter_read"]["correlation_id"]
    elif fault == "foreign_operator_packages_correlation_reused":
        gov["captured"]["exporter_readback"][
            "foreign_operator_packages_correlation_id"
        ] = gov["captured"]["foreign_exporter_read"]["operator_packages_correlation_id"]
    elif fault == "readback_operator_packages_correlation_reused":
        gov["captured"]["exporter_readback"]["operator_packages_correlation_id"] = gov[
            "captured"
        ]["exporter_read"]["operator_packages_correlation_id"]
    elif fault == "decision_role_export_denied":
        gov["negative_probes"]["decision_role_export_denied"] = False
    elif fault == "cross_tenant_export_denied":
        gov["negative_probes"]["cross_tenant_export_denied"] = False
    elif fault == "decision_refusal_proof_missing":
        gov["captured"].pop("decision_role_export_denied")
    elif fault == "decision_refusal_outcome_allow":
        gov["captured"]["decision_role_export_denied"]["canonical"]["authorization_outcome"] = "allow"
    elif fault == "decision_refusal_export_audit_nonzero":
        gov["captured"]["decision_role_export_denied"]["legacy"]["export_audit_event_count"] = 1
    elif fault == "decision_refusal_authz_event_reused":
        reused = gov["actor"]["verified_grants"]["exporter"]["event_id"]
        gov["captured"]["decision_role_export_denied"]["canonical"]["authorization_event_id"] = reused
    elif fault == "decision_refusal_ledger_match_nonzero":
        gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"]["correlation_match_count"] = 1
    elif fault == "decision_refusal_ledger_digest_changed":
        gov["captured"]["decision_role_export_denied"]["legacy"]["ledger"]["tenant_retained_digest"] = "0" * 64
    elif fault == "decision_refusal_ledger_status_403":
        gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"]["status"] = 403
    elif fault == "decision_refusal_canonical_foreign_audit_missing":
        gov["captured"]["decision_role_export_denied"]["canonical"].pop("foreign_audit")
    elif fault == "decision_refusal_legacy_foreign_audit_missing":
        gov["captured"]["decision_role_export_denied"]["legacy"].pop("foreign_audit")
    elif fault == "decision_refusal_canonical_foreign_audit_export_nonzero":
        gov["captured"]["decision_role_export_denied"]["canonical"]["foreign_audit"]["export_audit_event_count"] = 1
    elif fault == "decision_refusal_legacy_foreign_audit_export_nonzero":
        gov["captured"]["decision_role_export_denied"]["legacy"]["foreign_audit"]["export_audit_event_count"] = 1
    elif fault == "decision_refusal_canonical_foreign_audit_allow_nonzero":
        gov["captured"]["decision_role_export_denied"]["canonical"]["foreign_audit"]["foreign_allow_event_count"] = 1
    elif fault == "decision_refusal_canonical_foreign_audit_status_403":
        gov["captured"]["decision_role_export_denied"]["canonical"]["foreign_audit"]["status"] = 403
    elif fault == "decision_refusal_legacy_foreign_audit_status_500":
        gov["captured"]["decision_role_export_denied"]["legacy"]["foreign_audit"]["status"] = 500
    elif fault == "decision_refusal_canonical_foreign_audit_wrong_corr":
        gov["captured"]["decision_role_export_denied"]["canonical"]["foreign_audit"]["correlation_id"] = "corr-wrong"
    elif fault == "decision_refusal_legacy_foreign_audit_wrong_corr":
        gov["captured"]["decision_role_export_denied"]["legacy"]["foreign_audit"]["correlation_id"] = "corr-wrong"
    elif fault == "decision_refusal_canonical_foreign_audit_wrong_tenant":
        gov["captured"]["decision_role_export_denied"]["canonical"]["foreign_audit"]["tenant_id"] = gov["scope"]["tenant_id"]
    elif fault == "decision_refusal_exporter_exports_status_403":
        gov["captured"]["decision_role_export_denied"]["exporter_exports_status"] = 403
    elif fault == "decision_refusal_operator_packages_status_403":
        gov["captured"]["decision_role_export_denied"]["exporter_operator_packages_status"] = 403
    elif fault == "cross_refusal_proof_missing":
        gov["captured"].pop("cross_tenant_export_denied")
    elif fault == "cross_refusal_decision_id_altered":
        gov["captured"]["cross_tenant_export_denied"]["decision_id"] = "sitescore-decision-7001"
    elif fault == "cross_refusal_export_audit_nonzero":
        gov["captured"]["cross_tenant_export_denied"]["export_audit_event_count"] = 1
    elif fault == "cross_refusal_correlation_reused":
        reused_corr = gov["correlation_ids"]["export_evidence_package"]
        gov["correlation_ids"]["cross_tenant_export_denied"] = reused_corr
        gov["captured"]["cross_tenant_export_denied"]["correlation_id"] = reused_corr
    elif fault == "cross_refusal_home_ledger_match_nonzero":
        gov["captured"]["cross_tenant_export_denied"]["home_ledger"]["correlation_match_count"] = 1
    elif fault == "cross_refusal_foreign_ledger_match_nonzero":
        gov["captured"]["cross_tenant_export_denied"]["foreign_ledger"]["correlation_match_count"] = 1
    elif fault == "cross_refusal_foreign_ledger_digest_changed":
        gov["captured"]["cross_tenant_export_denied"]["foreign_ledger"]["tenant_retained_digest"] = "0" * 64
    elif fault == "cross_refusal_foreign_audit_export_nonzero":
        gov["captured"]["cross_tenant_export_denied"]["foreign_audit"]["export_audit_event_count"] = 1
    elif fault == "cross_refusal_foreign_audit_status_403":
        gov["captured"]["cross_tenant_export_denied"]["foreign_audit"]["status"] = 403
    elif fault == "cross_refusal_foreign_exports_status_403":
        gov["captured"]["cross_tenant_export_denied"]["foreign_exports_status"] = 403
    elif fault == "cross_refusal_foreign_operator_packages_status_403":
        gov["captured"]["cross_tenant_export_denied"]["foreign_operator_packages_status"] = 403
    elif fault == "cross_refusal_status_422":
        gov["captured"]["cross_tenant_export_denied"]["status"] = 422
    elif fault == "cross_refusal_version_mismatch":
        gov["captured"]["cross_tenant_export_denied"]["expected_decision_version"] = 999
    elif fault == "cross_refusal_period_outside_foreign":
        gov["captured"]["cross_tenant_export_denied"]["date_from"] = "2026-07-01T00:00:00+00:00"
        gov["captured"]["cross_tenant_export_denied"]["date_to"] = "2026-07-02T00:00:00+00:00"
    elif fault == "cross_refusal_has_doc_sha256_true":
        gov["captured"]["cross_tenant_export_denied"]["has_expected_document_sha256"] = True
    elif fault == "foreign_exporter_read_period_missing":
        gov["captured"]["foreign_exporter_read"].pop("period_start")
    elif fault == "exporter_readback_home_ledger_count_mismatch":
        gov["captured"]["exporter_readback"]["home_ledger"]["tenant_retained_count"] = 99
    elif fault == "exporter_readback_foreign_ledger_digest_changed":
        gov["captured"]["exporter_readback"]["foreign_ledger"]["tenant_retained_digest"] = "0" * 64
    elif fault == "operator_packages_status_403":
        gov["captured"]["exporter_readback"]["operator_packages_status"] = 403
    elif fault == "operator_packages_reason_tampered":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["reason"] = "tampered"
    elif fault == "operator_packages_audit_event_id_missing":
        gov["captured"]["exporter_readback"]["operator_packages"][0].pop("auditEventId", None)
    elif fault == "operator_packages_audit_event_id_mismatch":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["auditEventId"] = (
            "evt-other-export"
        )
    elif fault == "export_audit_event_id_mismatch":
        ref = next(r for r in gov["audit_refs"] if r["write"] == "export_evidence_package")
        ref["event_id"] = "evt-other-export"
    elif fault == "after_exports_foreign_tenant_id":
        gov["captured"]["exporter_readback"]["exports"][0]["tenant_id"] = fixtures.FOREIGN_TENANT
    elif fault == "after_exports_foreign_tenantId":
        gov["captured"]["exporter_readback"]["exports"][0]["tenantId"] = fixtures.FOREIGN_TENANT
    elif fault == "after_op_packages_foreign_tenant_id":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["tenant_id"] = fixtures.FOREIGN_TENANT
    elif fault == "after_op_packages_foreign_tenantId":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["tenantId"] = fixtures.FOREIGN_TENANT
    elif fault == "before_and_after_exports_foreign_tenant_id":
        prior = {
            "export_id": "evd-prior-foreign-tenant",
            "decision_id": "sitescore-decision-prior-0001",
            "tenant_id": fixtures.FOREIGN_TENANT,
        }
        gov["captured"]["exporter_read"]["exports"].insert(0, deepcopy(prior))
        gov["captured"]["exporter_read"]["count"] = len(gov["captured"]["exporter_read"]["exports"])
        gov["captured"]["exporter_readback"]["exports"].insert(0, deepcopy(prior))
        gov["captured"]["exporter_readback"]["count"] = len(
            gov["captured"]["exporter_readback"]["exports"]
        )
        gov["captured"]["decision_role_export_denied"]["exporter_exports"].insert(0, deepcopy(prior))
        gov["captured"]["decision_role_export_denied"]["exporter_exports_count"] = len(
            gov["captured"]["decision_role_export_denied"]["exporter_exports"]
        )
        gov["captured"]["cross_tenant_export_denied"]["exporter_exports"].insert(0, deepcopy(prior))
        gov["captured"]["cross_tenant_export_denied"]["exporter_exports_count"] = len(
            gov["captured"]["cross_tenant_export_denied"]["exporter_exports"]
        )
    elif fault == "before_and_after_op_packages_foreign_tenantId":
        prior = {
            "id": "evd-prior-foreign-op",
            "decisionId": "sitescore-decision-prior-0001",
            "tenantId": fixtures.FOREIGN_TENANT,
        }
        gov["captured"]["exporter_read"]["operator_packages"].insert(0, deepcopy(prior))
        gov["captured"]["exporter_read"]["operator_packages_count"] = len(
            gov["captured"]["exporter_read"]["operator_packages"]
        )
        gov["captured"]["exporter_readback"]["operator_packages"].insert(0, deepcopy(prior))
        gov["captured"]["exporter_readback"]["operator_packages_count"] = len(
            gov["captured"]["exporter_readback"]["operator_packages"]
        )
        gov["captured"]["decision_role_export_denied"]["exporter_operator_packages"].insert(
            0, deepcopy(prior)
        )
        gov["captured"]["decision_role_export_denied"]["exporter_operator_packages_count"] = len(
            gov["captured"]["decision_role_export_denied"]["exporter_operator_packages"]
        )
        gov["captured"]["cross_tenant_export_denied"]["exporter_operator_packages"].insert(
            0, deepcopy(prior)
        )
        gov["captured"]["cross_tenant_export_denied"]["exporter_operator_packages_count"] = len(
            gov["captured"]["cross_tenant_export_denied"]["exporter_operator_packages"]
        )
    elif fault == "foreign_exports_home_tenant_id":
        prior = {
            "export_id": "evd-foreign-carrying-home-tenant",
            "decision_id": "sitescore-decision-foreign-prior",
            "tenant_id": fixtures.TENANT,
        }
        gov["captured"]["foreign_exporter_read"]["exports"].append(deepcopy(prior))
        gov["captured"]["foreign_exporter_read"]["count"] = len(
            gov["captured"]["foreign_exporter_read"]["exports"]
        )
        gov["captured"]["cross_tenant_export_denied"]["foreign_exports"].append(deepcopy(prior))
        gov["captured"]["cross_tenant_export_denied"]["foreign_exports_count"] = len(
            gov["captured"]["cross_tenant_export_denied"]["foreign_exports"]
        )
    elif fault == "foreign_op_packages_home_tenantId":
        prior = {
            "id": "evd-foreign-op-carrying-home-tenant",
            "decisionId": "sitescore-decision-foreign-prior",
            "tenantId": fixtures.TENANT,
        }
        gov["captured"]["foreign_exporter_read"]["operator_packages"].append(deepcopy(prior))
        gov["captured"]["foreign_exporter_read"]["operator_packages_count"] = len(
            gov["captured"]["foreign_exporter_read"]["operator_packages"]
        )
        gov["captured"]["cross_tenant_export_denied"]["foreign_operator_packages"].append(
            deepcopy(prior)
        )
        gov["captured"]["cross_tenant_export_denied"]["foreign_operator_packages_count"] = len(
            gov["captured"]["cross_tenant_export_denied"]["foreign_operator_packages"]
        )
    elif fault == "exporter_read_coverage_missing":
        gov["captured"]["exporter_read"].pop("observer_coverage")
    elif fault == "exporter_read_coverage_complete_false":
        gov["captured"]["exporter_read"]["observer_coverage"]["complete"] = False
    elif fault == "exporter_read_coverage_confidential":
        gov["captured"]["exporter_read"]["observer_coverage"]["effective_classification"] = "CONFIDENTIAL"
    elif fault == "exporter_read_coverage_restricted":
        gov["captured"]["exporter_read"]["observer_coverage"]["effective_classification"] = "RESTRICTED"
    elif fault == "exporter_read_coverage_candidate_restricted":
        gov["captured"]["exporter_read"]["observer_coverage"]["candidate_scope"] = "restricted"
    elif fault == "exporter_read_coverage_axes_nonempty":
        gov["captured"]["exporter_read"]["observer_coverage"]["restricted_candidate_axes"] = ["store_ids"]
    elif fault == "exporter_read_coverage_missing_subkey":
        gov["captured"]["exporter_read"]["observer_coverage"].pop("covers_all_candidates")
    elif fault == "foreign_exporter_read_coverage_missing":
        gov["captured"]["foreign_exporter_read"].pop("observer_coverage")
    elif fault == "foreign_exporter_read_coverage_complete_false":
        gov["captured"]["foreign_exporter_read"]["observer_coverage"]["complete"] = False
    elif fault == "decision_refusal_canonical_coverage_missing":
        gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"].pop("observer_coverage")
    elif fault == "decision_refusal_canonical_covers_classifications_false":
        gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"]["observer_coverage"][
            "covers_all_classifications"
        ] = False
    elif fault == "decision_refusal_canonical_covers_candidates_false":
        gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"]["observer_coverage"][
            "covers_all_candidates"
        ] = False
    elif fault == "decision_refusal_canonical_confidential_complete_true":
        cov = gov["captured"]["decision_role_export_denied"]["canonical"]["ledger"]["observer_coverage"]
        cov["effective_classification"] = "CONFIDENTIAL"
        cov["complete"] = True
    elif fault == "decision_refusal_legacy_coverage_missing":
        gov["captured"]["decision_role_export_denied"]["legacy"]["ledger"].pop("observer_coverage")
    elif fault == "decision_refusal_legacy_coverage_complete_false":
        gov["captured"]["decision_role_export_denied"]["legacy"]["ledger"]["observer_coverage"][
            "complete"
        ] = False
    elif fault == "cross_refusal_home_coverage_missing":
        gov["captured"]["cross_tenant_export_denied"]["home_ledger"].pop("observer_coverage")
    elif fault == "cross_refusal_home_coverage_complete_false":
        gov["captured"]["cross_tenant_export_denied"]["home_ledger"]["observer_coverage"][
            "complete"
        ] = False
    elif fault == "cross_refusal_foreign_coverage_missing":
        gov["captured"]["cross_tenant_export_denied"]["foreign_ledger"].pop("observer_coverage")
    elif fault == "cross_refusal_foreign_coverage_complete_false":
        gov["captured"]["cross_tenant_export_denied"]["foreign_ledger"]["observer_coverage"][
            "complete"
        ] = False
    elif fault == "exporter_readback_home_coverage_missing":
        gov["captured"]["exporter_readback"]["home_ledger"].pop("observer_coverage")
    elif fault == "exporter_readback_home_coverage_complete_false":
        gov["captured"]["exporter_readback"]["home_ledger"]["observer_coverage"]["complete"] = False
    elif fault == "exporter_readback_foreign_coverage_missing":
        gov["captured"]["exporter_readback"]["foreign_ledger"].pop("observer_coverage")
    elif fault == "exporter_readback_foreign_coverage_complete_false":
        gov["captured"]["exporter_readback"]["foreign_ledger"]["observer_coverage"]["complete"] = False
    elif fault == "decision_refusal_exporter_exports_missing":
        gov["captured"]["decision_role_export_denied"].pop("exporter_exports")
    elif fault == "decision_refusal_operator_packages_missing":
        gov["captured"]["decision_role_export_denied"].pop("exporter_operator_packages")
    elif fault == "cross_refusal_exporter_exports_missing":
        gov["captured"]["cross_tenant_export_denied"].pop("exporter_exports")
    elif fault == "cross_refusal_operator_packages_missing":
        gov["captured"]["cross_tenant_export_denied"].pop("exporter_operator_packages")
    elif fault == "cross_refusal_foreign_exports_missing":
        gov["captured"]["cross_tenant_export_denied"].pop("foreign_exports")
    elif fault == "cross_refusal_foreign_operator_packages_missing":
        gov["captured"]["cross_tenant_export_denied"].pop("foreign_operator_packages")
    elif fault == "decision_refusal_exporter_exports_none":
        gov["captured"]["decision_role_export_denied"]["exporter_exports"] = None
    elif fault == "cross_refusal_foreign_operator_packages_none":
        gov["captured"]["cross_tenant_export_denied"]["foreign_operator_packages"] = None
    elif fault == "decision_refusal_exporter_exports_count_mismatch":
        gov["captured"]["decision_role_export_denied"]["exporter_exports_count"] = 99
    elif fault == "cross_refusal_foreign_exports_count_mismatch":
        gov["captured"]["cross_tenant_export_denied"]["foreign_exports_count"] = 99
    elif fault == "operator_packages_source_digest_missing":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["sourceDigest"] = None
    elif fault == "operator_packages_source_digest_mismatch":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["sourceDigest"] = "e" * 64
    elif fault == "operator_packages_bundle_checksum_mismatch":
        gov["captured"]["exporter_readback"]["operator_packages"][0]["bundleChecksum"] = "f" * 64
    elif fault == "exporter_readback_foreign_exports_missing":
        gov["captured"]["exporter_readback"].pop("foreign_exports")
    elif fault == "exporter_readback_foreign_exports_none":
        gov["captured"]["exporter_readback"]["foreign_exports"] = None
    elif fault == "exporter_readback_foreign_exports_status_403":
        gov["captured"]["exporter_readback"]["foreign_exports_status"] = 403
    elif fault == "exporter_readback_foreign_exports_count_mismatch":
        gov["captured"]["exporter_readback"]["foreign_exports_count"] = 99
    elif fault == "exporter_readback_foreign_operator_packages_missing":
        gov["captured"]["exporter_readback"].pop("foreign_operator_packages")
    elif fault == "exporter_readback_foreign_operator_packages_none":
        gov["captured"]["exporter_readback"]["foreign_operator_packages"] = None
    elif fault == "exporter_readback_foreign_operator_packages_status_403":
        gov["captured"]["exporter_readback"]["foreign_operator_packages_status"] = 403
    elif fault == "exporter_readback_foreign_operator_packages_count_mismatch":
        gov["captured"]["exporter_readback"]["foreign_operator_packages_count"] = 99
    elif fault == "cross_refusal_exporter_exports_foreign_decision":
        foreign_id = gov["scope"]["foreign_records"]["evidence_decision_id"]
        gov["captured"]["cross_tenant_export_denied"]["exporter_exports"].append(
            {
                "export_id": "evd-foreign-leak",
                "decision_id": foreign_id,
                "reason": "Leaked foreign decision",
                "generated_at": "2026-06-01T09:00:00+00:00",
                "period_start": "2026-05-01T00:00:00+00:00",
                "period_end": "2026-05-31T23:59:59+00:00",
                "retain_until": "2031-06-01T09:00:00+00:00",
                "legal_hold": False,
                "purged_at": None,
                "delivery_status": "pending",
                "external_acknowledged": False,
                "download_ready": False,
            }
        )
        gov["captured"]["cross_tenant_export_denied"]["exporter_exports_count"] = 1
    elif fault == "cross_refusal_operator_packages_foreign_decision":
        foreign_id = gov["scope"]["foreign_records"]["evidence_decision_id"]
        gov["captured"]["cross_tenant_export_denied"]["exporter_operator_packages"].append(
            {
                "id": "evd-foreign-op-leak",
                "decisionId": foreign_id,
                "reason": "Leaked foreign decision",
                "t": "2026-06-01T09:00:00+00:00",
                "range": "2026-05-01T00:00:00+00:00 – 2026-05-31T23:59:59+00:00",
                "retainUntil": "2031-06-01T09:00:00+00:00",
                "legalHold": False,
                "purgedAt": None,
                "deliveryStatus": "pending",
                "externalAcknowledged": False,
                "downloadReady": False,
            }
        )
        gov["captured"]["cross_tenant_export_denied"]["exporter_operator_packages_count"] = 1
    else:
        gov["scope"]["authorized_outcomes"]["governance_export"]["format"] = "pdf"
    _resealed_refusal(receipt, "governance")


def test_governance_preserves_existing_evidence_export_history_and_refuses_replacement() -> None:
    exporter_id = fixtures.account_id("governance.auditor")
    prior = {
        "_requested_by": exporter_id,
        "export_id": "evd-export-prior-0001",
        "decision_id": "sitescore-decision-prior-0001",
        "reason": "Prior canonical retained export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }
    web = fixtures.BusinessWeb()
    web.evidence_exports = [deepcopy(prior)]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)
    gov = receipt["journeys"]["governance"]
    after_exports = gov["captured"]["exporter_readback"]["exports"]
    assert len(after_exports) == 2
    assert after_exports[0]["export_id"] == prior["export_id"]
    assert after_exports[1]["export_id"] == gov["captured"]["evidence_export_id"]
    assert after_exports[1]["export_id"] != prior["export_id"]

    # Replacing or dropping prior history fails both runner and gate.
    class DropPriorHistoryWeb(fixtures.BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> fixtures.Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "POST"
                and path == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                self.evidence_exports = [self.evidence_exports[-1]]
            return resp

    bad_web = DropPriorHistoryWeb()
    bad_web.evidence_exports = [deepcopy(prior)]
    bad_receipt, _, _ = fixtures.run(bad_web)
    _assert_only_journey_fails(bad_receipt, "governance", "readback:exporter_evidence_exports")


def test_governance_receipt_accepts_delivered_new_and_prior_rows_and_rejects_illegal_transitions() -> None:
    exporter_id = fixtures.account_id("governance.auditor")
    prior = {
        "_requested_by": exporter_id,
        "export_id": "evd-export-prior-delivery",
        "decision_id": "sitescore-decision-prior-0002",
        "reason": "Prior pending export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }
    web = fixtures.BusinessWeb()
    web.evidence_exports = [deepcopy(prior)]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)

    # Valid transition: prior row pending -> delivered AND new export delivered.
    gov = receipt["journeys"]["governance"]
    for row in gov["captured"]["exporter_readback"]["exports"]:
        row["delivery_status"] = "delivered"
        row["external_acknowledged"] = True
        row["download_ready"] = True
    for row in gov["captured"]["exporter_readback"]["operator_packages"]:
        row["deliveryStatus"] = "delivered"
        row["externalAcknowledged"] = True
        row["downloadReady"] = True
    fixtures.reseal(receipt)
    _assert_full(receipt)

    # Illegal: mutate reason during pending -> delivered on prior canonical row.
    bad_reason = deepcopy(receipt)
    bad_reason["journeys"]["governance"]["captured"]["exporter_readback"]["exports"][0][
        "reason"
    ] = "tampered"
    _resealed_refusal(bad_reason, "governance")

    # Illegal: inconsistent delivered state on operator row (downloadReady=False).
    bad_op_state = deepcopy(receipt)
    bad_op_state["journeys"]["governance"]["captured"]["exporter_readback"]["operator_packages"][
        -1
    ]["downloadReady"] = False
    _resealed_refusal(bad_op_state, "governance")

    # Illegal: revert delivered -> pending on prior row.
    bad_revert = deepcopy(receipt)
    before_row = bad_revert["journeys"]["governance"]["captured"]["exporter_read"]["exports"][0]
    before_row["delivery_status"] = "delivered"
    before_row["external_acknowledged"] = True
    before_row["download_ready"] = True
    after_row = bad_revert["journeys"]["governance"]["captured"]["exporter_readback"]["exports"][0]
    after_row["delivery_status"] = "pending"
    after_row["external_acknowledged"] = False
    after_row["download_ready"] = False
    _resealed_refusal(bad_revert, "governance")

    # Illegal: delivering a purged or legal-held prior row.
    for flag_key, flag_val in (("purged_at", "2026-06-02T00:00:00+00:00"), ("legal_hold", True)):
        bad_flag = deepcopy(receipt)
        bad_flag["journeys"]["governance"]["captured"]["exporter_read"]["exports"][0][
            flag_key
        ] = flag_val
        bad_flag["journeys"]["governance"]["captured"]["exporter_readback"]["exports"][0][
            flag_key
        ] = flag_val
        _resealed_refusal(bad_flag, "governance")


def test_governance_receipt_enforces_sequential_canonical_and_operator_delivery_order() -> None:
    exporter_id = fixtures.account_id("governance.auditor")
    foreign_exporter_id = fixtures.account_id("foreign.auditor")
    prior = {
        "_requested_by": exporter_id,
        "export_id": "evd-export-prior-seq-home",
        "decision_id": "sitescore-decision-prior-seq-home",
        "reason": "Prior home export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }
    foreign_prior = {
        **deepcopy(prior),
        "_requested_by": foreign_exporter_id,
        "_tenant_id": fixtures.FOREIGN_TENANT,
        "export_id": "evd-export-prior-seq-foreign",
        "decision_id": "sitescore-decision-prior-seq-foreign",
        "reason": "Prior foreign export",
    }
    web = fixtures.BusinessWeb()
    web.evidence_exports = [deepcopy(prior), deepcopy(foreign_prior)]
    receipt, _, _ = fixtures.run(web)
    _assert_full(receipt)

    # Positive: preflight canonical pending -> operator delivered -> all subsequent reads delivered,
    # and new export canonical readback pending -> operator readback delivered.
    def _set_canonical(row: dict[str, Any], status: str) -> None:
        delivered = status == "delivered"
        row.update(
            delivery_status=status,
            external_acknowledged=delivered,
            download_ready=delivered,
        )

    def _set_operator(row: dict[str, Any], status: str) -> None:
        delivered = status == "delivered"
        row.update(
            deliveryStatus=status,
            externalAcknowledged=delivered,
            downloadReady=delivered,
        )

    def _home_stages(cap: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
        return [
            (cap["exporter_read"]["exports"][0], False),
            (cap["exporter_read"]["operator_packages"][0], True),
            (cap["decision_role_export_denied"]["exporter_exports"][0], False),
            (cap["decision_role_export_denied"]["exporter_operator_packages"][0], True),
            (cap["cross_tenant_export_denied"]["exporter_exports"][0], False),
            (cap["cross_tenant_export_denied"]["exporter_operator_packages"][0], True),
            (cap["exporter_readback"]["exports"][0], False),
            (cap["exporter_readback"]["operator_packages"][0], True),
        ]

    def _apply_home_states(cap: dict[str, Any], states: list[str]) -> None:
        for (row, is_op), state in zip(_home_stages(cap), states, strict=True):
            (_set_operator if is_op else _set_canonical)(row, state)

    def _apply_foreign_states(cap: dict[str, Any], states: list[str]) -> None:
        tail = "delivered" if "delivered" in states else "pending"
        expanded = [*states, tail, tail] if len(states) == 4 else states
        stages = [
            (cap["foreign_exporter_read"]["exports"][0], False),
            (cap["foreign_exporter_read"]["operator_packages"][0], True),
            (cap["cross_tenant_export_denied"]["foreign_exports"][0], False),
            (cap["cross_tenant_export_denied"]["foreign_operator_packages"][0], True),
            (cap["exporter_readback"]["foreign_exports"][0], False),
            (cap["exporter_readback"]["foreign_operator_packages"][0], True),
        ]
        for (row, is_op), state in zip(stages, expanded, strict=True):
            (_set_operator if is_op else _set_canonical)(row, state)

    valid_prog = deepcopy(receipt)
    cap = valid_prog["journeys"]["governance"]["captured"]
    _apply_home_states(
        cap,
        [
            "pending",
            "delivered",
            "delivered",
            "delivered",
            "delivered",
            "delivered",
            "delivered",
            "delivered",
        ],
    )
    _set_operator(cap["exporter_readback"]["operator_packages"][-1], "delivered")
    fixtures.reseal(valid_prog)
    _assert_full(valid_prog)

    # Positive: valid mid-probe completion for both home (H3->H4) and foreign (F2->F3, F3->F4).
    for home_states, foreign_states in (
        (
            [
                "pending",
                "pending",
                "pending",
                "delivered",
                "delivered",
                "delivered",
                "delivered",
                "delivered",
            ],
            ["pending", "pending", "delivered", "delivered"],
        ),
        (
            [
                "pending",
                "pending",
                "pending",
                "pending",
                "pending",
                "delivered",
                "delivered",
                "delivered",
            ],
            ["pending", "pending", "pending", "delivered"],
        ),
    ):
        valid_mid = deepcopy(receipt)
        cm = valid_mid["journeys"]["governance"]["captured"]
        _apply_home_states(cm, home_states)
        _apply_foreign_states(cm, foreign_states)
        _set_operator(cm["exporter_readback"]["operator_packages"][-1], "delivered")
        fixtures.reseal(valid_mid)
        _assert_full(valid_mid)

    # 0. Exact Codex counterexample (constant count): H1,H2,H3 pending -> H4 delivered ->
    # H5 pending -> H6,H7,H8 delivered. Must attribute ONLY to cross-tenant refusal probe.
    bad_codex = deepcopy(receipt)
    _apply_home_states(
        bad_codex["journeys"]["governance"]["captured"],
        [
            "pending",
            "pending",
            "pending",
            "delivered",
            "pending",
            "delivered",
            "delivered",
            "delivered",
        ],
    )
    codex_problems = fixtures.bj.journey_receipt_problems(
        fixtures.bj.JOURNEYS_BY_ID["governance"], bad_codex["journeys"]["governance"]
    )
    assert codex_problems == ["cross-tenant export refusal audit/source proof missing or invalid"]
    _resealed_refusal(bad_codex, "governance")

    # 0b. All other intermediate home regressions (constant count) with exact single attribution.
    for bad_states, expected_problem in (
        (
            ["pending", "delivered", "pending", "delivered", "delivered", "delivered", "delivered", "delivered"],
            "decision role export refusal audit/source proof missing or invalid",
        ),
        (
            ["pending", "pending", "delivered", "pending", "delivered", "delivered", "delivered", "delivered"],
            "decision role export refusal audit/source proof missing or invalid",
        ),
        (
            ["pending", "pending", "pending", "pending", "delivered", "pending", "delivered", "delivered"],
            "cross-tenant export refusal audit/source proof missing or invalid",
        ),
        (
            ["pending", "pending", "pending", "pending", "pending", "delivered", "pending", "delivered"],
            "exporter's own canonical evidence exports readback missing or different",
        ),
        (
            ["delivered", "pending", "delivered", "delivered", "delivered", "delivered", "delivered", "delivered"],
            "exporter's own canonical evidence exports readback missing or different",
        ),
    ):
        bad_mid = deepcopy(receipt)
        _apply_home_states(bad_mid["journeys"]["governance"]["captured"], bad_states)
        mid_problems = fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["governance"], bad_mid["journeys"]["governance"]
        )
        assert mid_problems == [expected_problem], (bad_states, mid_problems)
        _resealed_refusal(bad_mid, "governance")

    # 0c. Intermediate foreign regressions (constant count) with exact single attribution.
    for bad_foreign_states, expected_problem in (
        (
            ["pending", "delivered", "pending", "delivered"],
            "cross-tenant export refusal audit/source proof missing or invalid",
        ),
        (
            ["pending", "pending", "delivered", "pending"],
            "cross-tenant export refusal audit/source proof missing or invalid",
        ),
        (
            ["delivered", "pending", "delivered", "delivered"],
            "exporter's own canonical evidence exports readback missing or different",
        ),
        (
            ["pending", "pending", "pending", "delivered", "pending", "delivered"],
            "exporter's own canonical evidence exports readback missing or different",
        ),
        (
            ["pending", "pending", "pending", "pending", "delivered", "pending"],
            "exporter's own canonical evidence exports readback missing or different",
        ),
    ):
        bad_fmid = deepcopy(receipt)
        _apply_foreign_states(bad_fmid["journeys"]["governance"]["captured"], bad_foreign_states)
        fmid_problems = fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["governance"], bad_fmid["journeys"]["governance"]
        )
        assert fmid_problems == [expected_problem], (bad_foreign_states, fmid_problems)
        _resealed_refusal(bad_fmid, "governance")

    # 0d. Missing or null intermediate segments when prior rows are present.
    for cap_key, field in (
        ("decision_role_export_denied", "exporter_exports"),
        ("decision_role_export_denied", "exporter_operator_packages"),
        ("cross_tenant_export_denied", "exporter_exports"),
        ("cross_tenant_export_denied", "exporter_operator_packages"),
        ("cross_tenant_export_denied", "foreign_exports"),
        ("cross_tenant_export_denied", "foreign_operator_packages"),
    ):
        bad_missing = deepcopy(receipt)
        bad_missing["journeys"]["governance"]["captured"][cap_key].pop(field)
        _resealed_refusal(bad_missing, "governance")

    # 0e. Intermediate misbinding / cross-tenant leakage / count mismatch.
    bad_reason = deepcopy(receipt)
    bad_reason["journeys"]["governance"]["captured"]["decision_role_export_denied"][
        "exporter_exports"
    ][0]["reason"] = "tampered-mid-probe"
    _resealed_refusal(bad_reason, "governance")

    bad_foreign_reason = deepcopy(receipt)
    bad_foreign_reason["journeys"]["governance"]["captured"]["cross_tenant_export_denied"][
        "foreign_exports"
    ][0]["export_id"] = "evd-foreign-replaced"
    _resealed_refusal(bad_foreign_reason, "governance")

    bad_home_tenant = deepcopy(receipt)
    bad_home_tenant["journeys"]["governance"]["captured"]["decision_role_export_denied"][
        "exporter_exports"
    ][0]["tenant_id"] = fixtures.FOREIGN_TENANT
    _resealed_refusal(bad_home_tenant, "governance")

    bad_foreign_tenant = deepcopy(receipt)
    bad_foreign_tenant["journeys"]["governance"]["captured"]["cross_tenant_export_denied"][
        "foreign_operator_packages"
    ][0]["tenantId"] = fixtures.TENANT
    _resealed_refusal(bad_foreign_tenant, "governance")

    bad_mid_count = deepcopy(receipt)
    bad_mid_count["journeys"]["governance"]["captured"]["cross_tenant_export_denied"][
        "exporter_operator_packages_count"
    ] = 99
    _resealed_refusal(bad_mid_count, "governance")

    # 1. New export delivered in canonical readback -> pending in operator readback.
    bad_new = deepcopy(receipt)
    c1 = bad_new["journeys"]["governance"]["captured"]
    c1["exporter_readback"]["exports"][-1].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c1["exporter_readback"]["operator_packages"][-1].update(
        deliveryStatus="pending", externalAcknowledged=False, downloadReady=False
    )
    _resealed_refusal(bad_new, "governance")

    # 2. Prior export pending at preflight -> delivered in readback canonical -> pending in operator.
    bad_prior_rb = deepcopy(receipt)
    c2 = bad_prior_rb["journeys"]["governance"]["captured"]
    c2["exporter_readback"]["exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c2["exporter_readback"]["operator_packages"][0].update(
        deliveryStatus="pending", externalAcknowledged=False, downloadReady=False
    )
    _resealed_refusal(bad_prior_rb, "governance")

    # 3. Prior export delivered in preflight canonical -> pending in preflight operator.
    bad_prior_pre = deepcopy(receipt)
    c3 = bad_prior_pre["journeys"]["governance"]["captured"]
    c3["exporter_read"]["exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c3["exporter_read"]["operator_packages"][0].update(
        deliveryStatus="pending", externalAcknowledged=False, downloadReady=False
    )
    c3["exporter_readback"]["exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c3["exporter_readback"]["operator_packages"][0].update(
        deliveryStatus="delivered", externalAcknowledged=True, downloadReady=True
    )
    _resealed_refusal(bad_prior_pre, "governance")

    # 4. Prior export delivered in preflight operator -> pending in readback canonical.
    bad_cross_stage = deepcopy(receipt)
    c4 = bad_cross_stage["journeys"]["governance"]["captured"]
    c4["exporter_read"]["operator_packages"][0].update(
        deliveryStatus="delivered", externalAcknowledged=True, downloadReady=True
    )
    c4["decision_role_export_denied"]["exporter_exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c4["decision_role_export_denied"]["exporter_operator_packages"][0].update(
        deliveryStatus="delivered", externalAcknowledged=True, downloadReady=True
    )
    c4["cross_tenant_export_denied"]["exporter_exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c4["cross_tenant_export_denied"]["exporter_operator_packages"][0].update(
        deliveryStatus="delivered", externalAcknowledged=True, downloadReady=True
    )
    c4["exporter_readback"]["exports"][0].update(
        delivery_status="pending", external_acknowledged=False, download_ready=False
    )
    c4["exporter_readback"]["operator_packages"][0].update(
        deliveryStatus="delivered", externalAcknowledged=True, downloadReady=True
    )
    _resealed_refusal(bad_cross_stage, "governance")

    # 5. Foreign prior export delivered in preflight canonical -> pending in preflight operator.
    bad_foreign = deepcopy(receipt)
    c5 = bad_foreign["journeys"]["governance"]["captured"]
    c5["foreign_exporter_read"]["exports"][0].update(
        delivery_status="delivered", external_acknowledged=True, download_ready=True
    )
    c5["foreign_exporter_read"]["operator_packages"][0].update(
        deliveryStatus="pending", externalAcknowledged=False, downloadReady=False
    )
    _resealed_refusal(bad_foreign, "governance")

    # 6. Operator readback row with wrong auditEventId.
    bad_audit_id = deepcopy(receipt)
    bad_audit_id["journeys"]["governance"]["captured"]["exporter_readback"]["operator_packages"][
        -1
    ]["auditEventId"] = "evt-wrong-audit-id"
    _resealed_refusal(bad_audit_id, "governance")


def test_governance_gate_bidirectional_decision_isolation_and_unapproved_fields() -> None:
    """Round-14/15: formal gate enforces bidirectional decision isolation, export_id disjointness, and value types."""
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    gov_scope = receipt["journeys"]["governance"]["scope"]
    home_dec = gov_scope["records"]["evidence_decision_id"]
    foreign_dec = gov_scope["foreign_records"]["evidence_decision_id"]
    home_exporter_acct = gov_scope["account_ids"]["exporter"]
    foreign_exporter_acct = gov_scope["account_ids"]["foreign_exporter"]

    def _canon_row(export_id: str, dec_id: str) -> dict[str, Any]:
        return {
            "export_id": export_id,
            "decision_id": dec_id,
            "reason": "Cross-tenant decision test",
            "generated_at": "2026-06-01T09:00:00+00:00",
            "period_start": "2026-05-01T00:00:00+00:00",
            "period_end": "2026-05-31T23:59:59+00:00",
            "classification": "confidential",
            "masked": True,
            "retain_until": "2031-06-01T09:00:00+00:00",
            "legal_hold": False,
            "purged_at": None,
            "delivery_status": "pending",
            "external_acknowledged": False,
            "download_ready": False,
        }

    def _op_row(
        export_id: str,
        dec_id: str,
        entity_ref: str | None = None,
        *,
        program_label: Any = None,
        decision_version: Any = 1,
        source_digest: Any = "c" * 64,
        artifact_sha256: Any = "d" * 64,
        by: str = home_exporter_acct,
    ) -> dict[str, Any]:
        return {
            "id": export_id,
            "range": "2026-05-01T00:00:00+00:00 – 2026-05-31T23:59:59+00:00",
            "mod": "SiteScore",
            "fmt": "json",
            "t": "2026-06-01T09:00:00+00:00",
            "by": by,
            "module": "SiteScore",
            "entityRef": dec_id if entity_ref is None else entity_ref,
            "decisionId": dec_id,
            "decisionVersion": decision_version,
            "sections": ["decision_log", "audit"],
            "reason": "Cross-tenant decision test",
            "programLabel": program_label,
            "auditEventId": f"evt-{export_id}",
            "correlationId": f"corr-{export_id}",
            "sourceDigest": source_digest,
            "artifactSha256": artifact_sha256,
            "bundleChecksum": "a" * 64,
            "recordHash": "b" * 64,
            "classification": "confidential",
            "retentionPolicy": fixtures.bj.OPERATOR_EXPORT_RETENTION_CLASS,
            "retainUntil": "2031-06-01T09:00:00+00:00",
            "legalHold": False,
            "purgedAt": None,
            "deliveryStatus": "pending",
            "externalAcknowledged": False,
            "downloadReady": False,
        }

    def _prepend_home(cap: dict[str, Any], canon: dict[str, Any], op: dict[str, Any]) -> None:
        for container, c_key, o_key, c_cnt, o_cnt in (
            (cap["exporter_read"], "exports", "operator_packages", "count", "operator_packages_count"),
            (
                cap["decision_role_export_denied"],
                "exporter_exports",
                "exporter_operator_packages",
                "exporter_exports_count",
                "exporter_operator_packages_count",
            ),
            (
                cap["cross_tenant_export_denied"],
                "exporter_exports",
                "exporter_operator_packages",
                "exporter_exports_count",
                "exporter_operator_packages_count",
            ),
            (cap["exporter_readback"], "exports", "operator_packages", "count", "operator_packages_count"),
        ):
            container[c_key].insert(0, deepcopy(canon))
            container[c_cnt] = len(container[c_key])
            container[o_key].insert(0, deepcopy(op))
            container[o_cnt] = len(container[o_key])

    def _prepend_foreign(cap: dict[str, Any], canon: dict[str, Any], op: dict[str, Any]) -> None:
        for container, c_key, o_key, c_cnt, o_cnt in (
            (
                cap["foreign_exporter_read"],
                "exports",
                "operator_packages",
                "count",
                "operator_packages_count",
            ),
            (
                cap["cross_tenant_export_denied"],
                "foreign_exports",
                "foreign_operator_packages",
                "foreign_exports_count",
                "foreign_operator_packages_count",
            ),
            (
                cap["exporter_readback"],
                "foreign_exports",
                "foreign_operator_packages",
                "foreign_exports_count",
                "foreign_operator_packages_count",
            ),
        ):
            container[c_key].insert(0, deepcopy(canon))
            container[c_cnt] = len(container[c_key])
            container[o_key].insert(0, deepcopy(op))
            container[o_cnt] = len(container[o_key])

    # 1. Foreign history containing home decision (both canonical & operator consistent across all stages).
    for mode, op_dec, op_ent in (
        ("match", home_dec, home_dec),
        ("op_dec_only", home_dec, "unrelated-ref"),
        ("op_ent_only", "unrelated-dec", home_dec),
    ):
        bad = deepcopy(receipt)
        eid = f"evd-fh-{mode}"
        _prepend_foreign(
            bad["journeys"]["governance"]["captured"],
            _canon_row(eid, home_dec),
            _op_row(eid, op_dec, op_ent, by=foreign_exporter_acct),
        )
        _resealed_refusal(bad, "governance")

    # 2. Home history containing foreign decision (both canonical & operator consistent across all stages).
    for mode, op_dec, op_ent in (
        ("match", foreign_dec, foreign_dec),
        ("op_dec_only", foreign_dec, "unrelated-ref"),
        ("op_ent_only", "unrelated-dec", foreign_dec),
    ):
        bad = deepcopy(receipt)
        eid = f"evd-hf-{mode}"
        _prepend_home(
            bad["journeys"]["governance"]["captured"],
            _canon_row(eid, foreign_dec),
            _op_row(eid, op_dec, op_ent),
        )
        _resealed_refusal(bad, "governance")

    # 3. Positive canonical and operator readback rows carrying extra unapproved keys.
    bad_extra_canon = deepcopy(receipt)
    bad_extra_canon["journeys"]["governance"]["captured"]["exporter_readback"]["exports"][-1][
        "internal_extra_field"
    ] = "unapproved"
    _resealed_refusal(bad_extra_canon, "governance")

    bad_extra_op = deepcopy(receipt)
    bad_extra_op["journeys"]["governance"]["captured"]["exporter_readback"]["operator_packages"][
        -1
    ]["internal_extra_field"] = "unapproved"
    _resealed_refusal(bad_extra_op, "governance")

    # 4. Round-15 Finding 1: stable prior row with object programLabel, missing/mismatched entityRef,
    #    and positive readback row with missing/mismatched entityRef.
    bad_label = deepcopy(receipt)
    _prepend_home(
        bad_label["journeys"]["governance"]["captured"],
        _canon_row("evd-r15-obj-label", "sitescore-decision-prior-r15"),
        _op_row(
            "evd-r15-obj-label",
            "sitescore-decision-prior-r15",
            program_label={"nested": "not-a-string"},
        ),
    )
    _resealed_refusal(bad_label, "governance")

    bad_prior_ent_missing = deepcopy(receipt)
    op_missing = _op_row("evd-r15-ent-miss", "sitescore-decision-prior-r15")
    op_missing.pop("entityRef", None)
    _prepend_home(
        bad_prior_ent_missing["journeys"]["governance"]["captured"],
        _canon_row("evd-r15-ent-miss", "sitescore-decision-prior-r15"),
        op_missing,
    )
    _resealed_refusal(bad_prior_ent_missing, "governance")

    bad_prior_ent_mismatch = deepcopy(receipt)
    _prepend_home(
        bad_prior_ent_mismatch["journeys"]["governance"]["captured"],
        _canon_row("evd-r15-ent-mis", "sitescore-decision-prior-r15"),
        _op_row("evd-r15-ent-mis", "sitescore-decision-prior-r15", "sitescore-decision-other"),
    )
    _resealed_refusal(bad_prior_ent_mismatch, "governance")

    bad_rb_ent_missing = deepcopy(receipt)
    bad_rb_ent_missing["journeys"]["governance"]["captured"]["exporter_readback"][
        "operator_packages"
    ][-1].pop("entityRef", None)
    _resealed_refusal(bad_rb_ent_missing, "governance")

    bad_rb_ent_mismatch = deepcopy(receipt)
    bad_rb_ent_mismatch["journeys"]["governance"]["captured"]["exporter_readback"][
        "operator_packages"
    ][-1]["entityRef"] = "sitescore-decision-wrong-ref"
    _resealed_refusal(bad_rb_ent_mismatch, "governance")

    # Positive control: legal nullable fields on stable prior row accepted by gate.
    good_nullables = deepcopy(receipt)
    _prepend_home(
        good_nullables["journeys"]["governance"]["captured"],
        _canon_row("evd-r15-nullables", "sitescore-decision-prior-r15"),
        _op_row(
            "evd-r15-nullables",
            "sitescore-decision-prior-r15",
            program_label=None,
            decision_version=None,
            source_digest=None,
            artifact_sha256=None,
        ),
    )
    assert (
        fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["governance"], good_nullables["journeys"]["governance"]
        )
        == []
    )

    # 5. Round-15 Finding 2: two tenants share the same export_id for an unrelated decision,
    #    with BOTH canonical and operator formats identical and stable across ALL stages.
    shared_dec = "sitescore-decision-unrelated-shared"
    shared_eid = "evd-shared-cross-tenant-id"
    bad_shared = deepcopy(receipt)
    _prepend_home(
        bad_shared["journeys"]["governance"]["captured"],
        _canon_row(shared_eid, shared_dec),
        _op_row(shared_eid, shared_dec),
    )
    _prepend_foreign(
        bad_shared["journeys"]["governance"]["captured"],
        _canon_row(shared_eid, shared_dec),
        _op_row(shared_eid, shared_dec, by=foreign_exporter_acct),
    )
    _resealed_refusal(bad_shared, "governance")

    # Positive control: distinct export_ids across home and foreign pass the gate.
    good_distinct = deepcopy(receipt)
    _prepend_home(
        good_distinct["journeys"]["governance"]["captured"],
        _canon_row("evd-home-distinct-id", shared_dec),
        _op_row("evd-home-distinct-id", shared_dec),
    )
    _prepend_foreign(
        good_distinct["journeys"]["governance"]["captured"],
        _canon_row("evd-foreign-distinct-id", shared_dec),
        _op_row("evd-foreign-distinct-id", shared_dec, by=foreign_exporter_acct),
    )
    assert (
        fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["governance"], good_distinct["journeys"]["governance"]
        )
        == []
    )

    # 6. Round-17 Finding 3: stably misplaced 'by' on prior operator history rows rejected on both tenants.
    bad_home_actor = deepcopy(receipt)
    _prepend_home(
        bad_home_actor["journeys"]["governance"]["captured"],
        _canon_row("evd-r18-home-bad-by", shared_dec),
        _op_row("evd-r18-home-bad-by", shared_dec, by=foreign_exporter_acct),
    )
    _resealed_refusal(bad_home_actor, "governance")

    bad_foreign_actor = deepcopy(receipt)
    _prepend_foreign(
        bad_foreign_actor["journeys"]["governance"]["captured"],
        _canon_row("evd-r18-foreign-bad-by", shared_dec),
        _op_row("evd-r18-foreign-bad-by", shared_dec, by=home_exporter_acct),
    )
    _resealed_refusal(bad_foreign_actor, "governance")

    # 7. Round-18 Finding 2: new operator readback row programLabel must match authorized outcome or null.
    bad_unexpected_label = deepcopy(receipt)
    assert "program_label" not in bad_unexpected_label["journeys"]["governance"]["scope"][
        "authorized_outcomes"
    ]["governance_export"]
    bad_unexpected_label["journeys"]["governance"]["captured"]["exporter_readback"][
        "operator_packages"
    ][-1]["programLabel"] = "unexpected-label"
    _resealed_refusal(bad_unexpected_label, "governance")

    for bad_spec_label in (None, "wrong-label"):
        bad_specified_label = deepcopy(receipt)
        bad_specified_label["journeys"]["governance"]["scope"]["authorized_outcomes"][
            "governance_export"
        ]["program_label"] = "Q4-Board-Pack"
        bad_specified_label["journeys"]["governance"]["captured"]["exporter_readback"][
            "operator_packages"
        ][-1]["programLabel"] = bad_spec_label
        _resealed_refusal(bad_specified_label, "governance")

    # 8. Round-18 Finding 3: all 7 operator history recorded correlation_id and count fields enforced.
    op_slots = [
        ("exporter_read", "operator_packages_correlation_id", "operator_packages_count"),
        ("foreign_exporter_read", "operator_packages_correlation_id", "operator_packages_count"),
        (
            "decision_role_export_denied",
            "exporter_operator_packages_correlation_id",
            "exporter_operator_packages_count",
        ),
        (
            "cross_tenant_export_denied",
            "exporter_operator_packages_correlation_id",
            "exporter_operator_packages_count",
        ),
        (
            "cross_tenant_export_denied",
            "foreign_operator_packages_correlation_id",
            "foreign_operator_packages_count",
        ),
        ("exporter_readback", "operator_packages_correlation_id", "operator_packages_count"),
        (
            "exporter_readback",
            "foreign_operator_packages_correlation_id",
            "foreign_operator_packages_count",
        ),
    ]
    for cap_key, corr_key, count_key in op_slots:
        reused_corr = (
            receipt["journeys"]["governance"]["captured"]["foreign_exporter_read"]["correlation_id"]
            if cap_key != "foreign_exporter_read"
            else receipt["journeys"]["governance"]["captured"]["exporter_read"]["correlation_id"]
        )
        for bad_corr in (None, "", "   ", " padded-corr ", reused_corr):
            bad_c = deepcopy(receipt)
            if bad_corr is None:
                bad_c["journeys"]["governance"]["captured"][cap_key].pop(corr_key, None)
            else:
                bad_c["journeys"]["governance"]["captured"][cap_key][corr_key] = bad_corr
            _resealed_refusal(bad_c, "governance")
        for bad_count in (True, -1, 99, "1", None):
            bad_n = deepcopy(receipt)
            if bad_count is None:
                bad_n["journeys"]["governance"]["captured"][cap_key].pop(count_key, None)
            else:
                bad_n["journeys"]["governance"]["captured"][cap_key][count_key] = bad_count
            _resealed_refusal(bad_n, "governance")


def _isolation(entry: dict[str, Any]) -> dict[str, Any]:
    return entry["captured"]["cross_tenant_issue"]


@pytest.mark.parametrize("tamper", [
    pytest.param(lambda e: e["captured"].pop("cross_tenant_issue"), id="no-proof"),
    pytest.param(lambda e: e["captured"].update(cross_tenant_issue=[]), id="proof-not-an-object"),
    *(
        pytest.param(lambda e, n=name: _isolation(e).pop(n), id=f"no-{name}")
        for name in ("owner_read", "refusal", "owner_reread")
    ),
    *(
        pytest.param(lambda e, n=name, k=key, v=value: _isolation(e)[n].update({k: v}),
                     id=f"{name}-{key}-{index}")
        for name in ("owner_read", "owner_reread")
        for index, (key, value) in enumerate([
            ("status", 404), ("status", True), ("status", "200"),
            ("record_id", "SO-ISS-9902"), ("record_id", "SO-ISS-1001"), ("record_id", None),
            ("tenant_id", fixtures.TENANT), ("tenant_id", None),
            ("store_id", None), ("store_id", "ST-0991"),
            ("correlation_id", ""), ("correlation_id", "corr-invented-by-tampering "),
        ])
        # A reread correlation nobody else used contradicts nothing in the receipt.
        if (name, value) != ("owner_reread", "corr-invented-by-tampering ")
    ),
    *(
        pytest.param(lambda e, k=key, v=value: _isolation(e)["refusal"].update({k: v}),
                     id=f"refusal-{key}-{index}")
        for index, (key, value) in enumerate([
            ("status", 200), ("status", 422), ("status", 401), ("status", "404"), ("status", None),
            ("body_read", False), ("body_read", 1),
            ("content_paths", ["$.issue"]), ("content_paths", None), ("correlation_id", None),
        ])
    ),
    pytest.param(
        lambda e: _isolation(e)["owner_reread"].update(
            correlation_id=_isolation(e)["owner_read"]["correlation_id"]),
        id="one-owner-read-twice",
    ),
    pytest.param(
        lambda e: _isolation(e)["refusal"].update(
            correlation_id=e["correlation_ids"]["transition"]),
        id="refusal-is-the-write",
    ),
    pytest.param(lambda e: e["scope"]["foreign_records"].update(issue_id="SO-ISS-9902"),
                 id="scope-names-another-issue"),
    pytest.param(lambda e: e["scope"]["foreign_records"].update(store_id="ST-0991"),
                 id="scope-names-another-store"),
    pytest.param(lambda e: e["scope"].update(foreign_tenant_id=str(uuid4())),
                 id="scope-names-another-tenant"),
    pytest.param(lambda e: e["actor"]["verified_grants"].pop("foreign_reader"), id="no-grant"),
    pytest.param(
        lambda e: e["actor"]["verified_grants"]["foreign_reader"].update(
            tenant_id=fixtures.TENANT),
        id="grant-of-the-home-tenant",
    ),
    pytest.param(
        lambda e: e["actor"]["verified_business_roles"].update(foreign_reader=["auditor"]),
        id="reader-without-the-role",
    ),
    pytest.param(lambda e: e["negative_probes"].update(cross_tenant_denied=False), id="probe-false"),
    pytest.param(
        lambda e: e.update(checks=[
            row for row in e["checks"] if row["name"] != "read:foreign_issue_binding"]),
        id="no-binding-check",
    ),
])
def test_resealed_operations_isolation_evidence_tamper_is_blocked(tamper: Any) -> None:
    receipt, _, _ = fixtures.run()
    _assert_full(receipt)
    tamper(receipt["journeys"]["operations"])
    _resealed_refusal(receipt, "operations")


def test_operations_receipt_resting_on_the_refusal_alone_is_blocked() -> None:
    """The receipt of a run before this proof existed: a 404, a true probe, no owner read."""
    receipt, _, _ = fixtures.run()
    entry = receipt["journeys"]["operations"]
    entry["captured"].pop("cross_tenant_issue")
    for holder in (entry["actor"]["subjects"], entry["actor"]["account_ids"],
                   entry["actor"]["verified_business_roles"], entry["actor"]["verified_grants"],
                   entry["scope"]["actors"], entry["scope"]["account_ids"]):
        holder.pop("foreign_reader")
    entry["checks"] = [
        row for row in entry["checks"]
        if "foreign_reader" not in row["name"] and "foreign_issue" not in row["name"]
    ]
    assert entry["negative_probes"]["cross_tenant_denied"] is True
    _resealed_refusal(receipt, "operations")
    assert any(
        "cross-tenant issue isolation not proven" in problem
        for problem in fixtures.bj.journey_receipt_problems(
            fixtures.bj.JOURNEYS_BY_ID["operations"], entry)
    )


def test_missing_foreign_issue_reaches_the_full_acceptance_gate() -> None:
    web = fixtures.BusinessWeb()
    web.foreign_issue = None
    receipt, _, _ = fixtures.run(web)
    _assert_only_journey_fails(
        receipt, "operations", "read:read_foreign_issue", status="BLOCKED")


def test_six_journey_17_slot_inventory_and_nine_invited_account_plan() -> None:
    assert fixtures.bj.SCOPE_SCHEMA_VERSION == 2
    assert fixtures.bj.RECEIPT_SCHEMA_VERSION == 3

    slot_counts = tuple(len(fixtures.bj.JOURNEYS_BY_ID[jid].actors) for jid in fixtures.bj.JOURNEY_IDS)
    assert slot_counts == (3, 3, 3, 4, 2, 2)
    assert sum(slot_counts) == 17

    foreign_positions = {
        (jid, slot)
        for jid in fixtures.bj.JOURNEY_IDS
        for slot in fixtures.bj.JOURNEYS_BY_ID[jid].actors
        if slot in fixtures.bj.FOREIGN_ACTOR_SLOTS
    }
    assert fixtures.bj.FOREIGN_ACTOR_SLOTS == frozenset({"foreign_exporter", "foreign_reader"})
    assert foreign_positions == {
        ("operations", "foreign_reader"),
        ("governance", "foreign_exporter"),
    }

    home_tenant = fixtures.TENANT
    foreign_tenant = fixtures.FOREIGN_TENANT
    # Exact 10-account plan from dev-prerequisites.md §4.4:
    # 1 existing/optional home operations_manager + 7 new home + 2 new foreign = 9 invited accounts.
    accounts: dict[str, tuple[str, frozenset[str], bool]] = {
        "sim-acc-opsmgr-01": (home_tenant, frozenset({"operations_manager"}), False),
        "sim-acc-pricing-01": (home_tenant, frozenset({"pricing_manager"}), True),
        "sim-acc-marketing-01": (home_tenant, frozenset({"marketing_manager"}), True),
        "sim-acc-exec-01": (home_tenant, frozenset({"executive", "expansion_user"}), True),
        "sim-acc-exec-02": (home_tenant, frozenset({"executive"}), True),
        "sim-acc-franchisee-01": (home_tenant, frozenset({"franchisee"}), True),
        "sim-acc-reviewer-01": (home_tenant, frozenset({"site_reviewer", "expansion_user"}), True),
        "sim-acc-exporter-01": (home_tenant, frozenset({"auditor", "site_reviewer"}), True),
        "sim-acc-foreign-exporter-01": (foreign_tenant, frozenset({"auditor", "site_reviewer"}), True),
        "sim-acc-foreign-ops-01": (foreign_tenant, frozenset({"operations_manager"}), True),
    }
    assert sum(1 for _, _, invited in accounts.values() if invited) == 9
    assert sum(1 for t, _, invited in accounts.values() if invited and t == foreign_tenant) == 2

    plan: dict[str, dict[str, str]] = {
        "operations": {
            "primary": "sim-acc-opsmgr-01",
            "foreign_reader": "sim-acc-foreign-ops-01",
            "denied": "sim-acc-pricing-01",
        },
        "growth": {
            "primary": "sim-acc-pricing-01",
            "marketer": "sim-acc-marketing-01",
            "denied": "sim-acc-opsmgr-01",
        },
        "expansion": {
            "primary": "sim-acc-exec-01",
            "approver": "sim-acc-exec-02",
            "denied": "sim-acc-pricing-01",
        },
        "governance": {
            "primary": "sim-acc-opsmgr-01",
            "exporter": "sim-acc-exporter-01",
            "foreign_exporter": "sim-acc-foreign-exporter-01",
            "denied": "sim-acc-marketing-01",
        },
        "franchise": {
            "primary": "sim-acc-franchisee-01",
            "denied": "sim-acc-opsmgr-01",
        },
        "intake": {
            "primary": "sim-acc-reviewer-01",
            "denied": "sim-acc-pricing-01",
        },
    }

    for jid, slots in plan.items():
        spec = fixtures.bj.JOURNEYS_BY_ID[jid]
        assert set(slots) == set(spec.actors)
        assert len(set(slots.values())) == len(slots)
        for slot, username in slots.items():
            tenant, roles, _ = accounts[username]
            assert tenant == fixtures.bj._slot_expected_tenant(home_tenant, foreign_tenant, slot)
            assert fixtures.bj._slot_business_roles_authorized(spec, slot, roles)
            assert not fixtures.bj._slot_business_roles_authorized(
                spec, slot, roles | {"platform_admin"}
            )
            allowed_audit = fixtures.bj._slot_audit_roles(spec, slot)
            assert roles <= SIMULATED_BUSINESS_ROLES | allowed_audit
            perms = rbac.permissions_for(frozenset(Role(r) for r in roles))
            steps = [
                step
                for step in (spec.read, *spec.writes, spec.readback, *spec.extra_reads)
                if step.actor == slot
            ]
            if spec.job is not None and spec.job.actor == slot and spec.job.result_read is not None:
                steps.append(spec.job.result_read)
            for step in steps:
                pairs = (
                    [(act, step.authorization[1]) for act in step.authorization_actions.values()]
                    if step.authorization_actions
                    else ([step.authorization] if any(step.authorization) else [])
                )
                for action, resource in pairs:
                    if resource == "listing_collection":
                        continue
                    assert any(p.matches(resource, rbac.Action(action)) for p in perms), (
                        jid, slot, username, step.name, action, resource
                    )

    # Merging the two foreign slots onto one account violates shared role/audit rules,
    # proving the 9th invited account is required rather than optional.
    for audit_role in ("auditor", "compliance_officer"):
        merged_roles = frozenset({"operations_manager", audit_role})
        assert not fixtures.bj._slot_business_roles_authorized(
            fixtures.bj.JOURNEYS_BY_ID["governance"], "foreign_exporter", merged_roles
        )
        assert audit_role not in fixtures.bj._slot_audit_roles(
            fixtures.bj.JOURNEYS_BY_ID["operations"], "foreign_reader"
        )


def test_simulated_ten_account_shared_plan_passes_all_17_slots_while_8_account_merge_blocks() -> None:
    shared_actors: dict[str, dict[str, str]] = {
        "operations": {
            "primary": "ops.manager",
            "foreign_reader": "foreign.ops",
            "denied": "pricing.manager",
        },
        "growth": {
            "primary": "pricing.manager",
            "marketer": "marketing.manager",
            "denied": "ops.manager",
        },
        "expansion": {
            "primary": "network.planner",
            "approver": "network.approver",
            "denied": "pricing.manager",
        },
        "governance": {
            "primary": "ops.manager",
            "exporter": "governance.auditor",
            "foreign_exporter": "foreign.auditor",
            "denied": "marketing.manager",
        },
        "franchise": {
            "primary": "franchisee.owner",
            "denied": "ops.manager",
        },
        "intake": {
            "primary": "intake.manager",
            "denied": "pricing.manager",
        },
    }
    scope, env, readback = fixtures.simulated_six_journey_inputs(fixtures.DEV_ADMIN_DIGEST)
    for jid, slots in shared_actors.items():
        scope["journeys"][jid]["actors"] = dict(slots)
        scope["journeys"][jid]["account_ids"] = {
            slot: fixtures.account_id(name) for slot, name in slots.items()
        }
    env.update(fixtures.credential_env(shared_actors))

    assert scope["schema_version"] == 2
    receipt, _, _ = fixtures.run_simulated(scope=scope, environ=env, identity_provenance=readback)
    assert receipt["schema_version"] == 3
    assert receipt["scope_authorization"]["evidence_class"] == "SIMULATED"
    assert receipt["summary"]["statuses"] == {j: "PASSED" for j in fixtures.bj.JOURNEY_IDS}
    assert receipt["summary"]["full_acceptance_eligible"] is False
    proof = receipt["journeys"]["operations"]["captured"]["cross_tenant_issue"]
    assert proof["owner_read"]["status"] == 200
    assert proof["owner_reread"]["status"] == 200
    assert proof["refusal"]["status"] in fixtures.bj.CROSS_TENANT_ISSUE_REFUSALS
    assert proof["refusal"]["content_paths"] == []
    report = fixtures.gate_report(
        receipt,
        expected_manifest_digest=fixtures.DEV_ADMIN_DIGEST,
        release_profile="dev-admin",
    )
    assert report["release_profile"]["full_product_acceptance_claimed"] is False

    # Reusing foreign.auditor (8-account attempt) or home ops.manager for operations.foreign_reader
    # must block operations with zero writes.
    for bad_reader in ("foreign.auditor", "ops.manager"):
        bad_scope = deepcopy(scope)
        bad_env = dict(env)
        bad_scope["journeys"]["operations"]["actors"]["foreign_reader"] = bad_reader
        bad_scope["journeys"]["operations"]["account_ids"]["foreign_reader"] = fixtures.account_id(
            bad_reader
        )
        prefix = fixtures.bj.JOURNEYS_BY_ID["operations"].env_prefix("foreign_reader")
        bad_env[f"{prefix}_USERNAME"] = bad_reader
        bad_env[f"{prefix}_PASSWORD"] = fixtures.password_for(bad_reader)
        bad_receipt, bad_web, _ = fixtures.run_simulated(
            scope=bad_scope,
            environ=bad_env,
            selection=["operations"],
            identity_provenance=readback,
        )
        fixtures.assert_simulated_blocked_without_effects(bad_receipt, bad_web, ("operations",))

    # Foreign reader store scope must belong to the foreign tenant and exclude the home store.
    scoped_scope = deepcopy(scope)
    scoped_scope["journeys"]["operations"]["records"]["store_id"] = "ST-0412"
    scoped_scope["journeys"]["operations"]["foreign_records"]["store_id"] = "ST-0990"
    op_spec = fixtures.bj.JOURNEYS_BY_ID["operations"]
    op_scope, op_blockers = fixtures.bj.journey_scope(op_spec, scoped_scope["journeys"]["operations"])
    assert op_scope is not None and not op_blockers
    dummy_result = fixtures.bj.JourneyResult(
        journey_id="operations", selector=op_spec.selector
    )
    dummy_runner = fixtures.bj.JourneyRunner(
        op_spec,
        web=fixtures.BusinessWeb(),
        web_origin=fixtures.WEB_ORIGIN,
        scope=op_scope,
        binding=fixtures.bj.ReleaseBinding(
            release_sha=fixtures.SHA,
            manifest_digest=fixtures.DEV_ADMIN_DIGEST,
            profile="dev-admin",
            caller_profile="",
        ),
        credentials={},
        run_id="offline-store-scope-check",
        result=dummy_result,
    )
    assert dummy_runner._slot_store_requirements("foreign_reader") == (
        ("ST-0990",),
        ("ST-0412",),
        False,
    )

    for held_stores, expected_status in (([], "PASSED"), (["ST-0990"], "PASSED"), (["ST-0412"], "BLOCKED")):
        foreign_rows = fixtures.simulated_identity_readback(
            fixtures.DEV_ADMIN_DIGEST, tenant=fixtures.FOREIGN_TENANT
        )
        record, events, _ = fixtures._make_simulated_actor_bundle(
            "foreign.ops",
            ["operations_manager"],
            store_ids=held_stores,
            tenant_id=fixtures.FOREIGN_TENANT,
            issuer_id=fixtures.FOREIGN_SIM_ISSUER_ID,
        )
        event_ids = {event["event_id"] for event in events}
        foreign_rows = fixtures.replace(
            foreign_rows,
            users=[*(u for u in foreign_rows.users if u["subject_id"] != record["subject_id"]), record],
            audit_events=[*(e for e in foreign_rows.audit_events if e["event_id"] not in event_ids), *events],
        )
        scoped_receipt, scoped_web, _ = fixtures.run_simulated(
            scope=scoped_scope,
            environ=env,
            selection=["operations"],
            identity_provenance=readback,
            foreign_identity_provenance=foreign_rows,
        )
        assert scoped_receipt["journeys"]["operations"]["status"] == expected_status
        if expected_status == "BLOCKED":
            fixtures.assert_simulated_blocked_without_effects(
                scoped_receipt, scoped_web, ("operations",)
            )


def test_acceptance_docs_stay_aligned_with_live_journey_definitions() -> None:
    prereq = (
        fixtures.ROOT
        / "docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md"
    ).read_text(encoding="utf-8")
    design = (fixtures.ROOT / "docs/design/ODP_BUSINESS_LIVE_JOURNEYS.md").read_text(
        encoding="utf-8"
    )
    readme = (fixtures.ROOT / "docs/evidence/live-business-journeys/README.md").read_text(
        encoding="utf-8"
    )

    for text in (prereq, design, readme):
        assert "foreign_reader" in text
        assert "foreign_exporter" in text
        assert "schema_version: 2" in text
        assert "schema_version: 3" in text

    assert "Scope and receipt schema are now **version 2**" not in readme
    assert "Scope and receipt schema are now version 2" not in readme

    assert "跨租戶測試只看是否被拒絕" not in prereq
    for marker in (
        "3+3+3+4+2+2 = 17",
        "9 個帳號",
        "sim-acc-foreign-ops-01",
        "52002455963",
        "6141dc09a9b758f7840e0c635aa567a7a59ed7d6",
        "d31407a43f850d7cafad86b2691bf27f53d34bf8",
        "sha256:1648b5dcadc336c463062b56a9b11315145ced14be298f0f094f77f48c56fbdc",
        "oday-migration-r-d31407a43f85-z682p",
        "2026-12-26T20:48:58Z",
        "DEV-11",
        "16 位置",
        "6b52f8cf",
        "ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001",
        "未核准清單",
    ):
        assert marker in prereq, marker

    for spec in fixtures.bj.JOURNEYS:
        assert spec.selector in design, spec.journey_id
    for slot in fixtures.bj.ACTOR_SLOTS:
        assert f"`{slot}`" in design, slot
    intake_line = next(line for line in design.splitlines() if line.startswith("| intake "))
    assert "site_reviewer" in intake_line
    assert "expansion_user" in intake_line
