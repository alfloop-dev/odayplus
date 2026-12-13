# SIMULATED assumptions and offline receipt review for #1891

## Scope and provenance

**Overall evidence-completeness assessment: BLOCKED (SIMULATED, historical input only).**
This document is not a live execution receipt, admission, human decision/signature,
or evidence that any journey passed actual business acceptance.

- Parent: `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001` (Codex2; independent review Antigravity2).
- Documentation delivery: `ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-2` (Pi; independent review Codex).
  Reconnect here after review; the delivery commit/PR is linked on the parent card.
- Compared against `origin/dev` at `4c4937e8fa0340b4c05d348272d678afba6faa45`
  (includes #1922). Neither the runtime packet nor this human-decisions file
  exists at that commit; this does not mean the historical #1891 packet was merged.
- Recovered the unversioned draft from
  `/home/lupin/.local/state/development-supervisor/work/docs/evidence/human-decisions/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/SIMULATED_ASSUMPTIONS.md`.
  That workspace's HEAD was `1f56e966be5d0da9a244e236a2318cc073cea444`;
  the file is **not** in that Git tree. Recovered draft bytes SHA-256:
  `22b99929730d9fc35aa9366c42fd1ed50112f835345d04e13b41b78ff5577232`.
  Its eleven-row table and BLOCKED assessment are retained and expanded here.
- Historical source: [PR #1891](https://github.com/alfloop-dev/odayplus/pull/1891),
  fixed commit `65db5e7488167d593406cf55ed221f140ed033e6`, directory
  `docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/`:
  `README.md`, `SIMULATED_ASSUMPTIONS.md`, `sim-six-journeys-receipt.json`.
  The original assumptions are narrative, not the required four-column table;
  README's PASSED/route-check descriptions are historical claims, not this verdict.
- Receipt records `executed_at=2026-12-09T13:07:42.829222+00:00`,
  `run_tag=sim3-20261209T130446Z-612919`. SHA-256 of its **original Git file bytes**:
  `e4071896dab8e4535337924e40985723c3d1be34a410e2a0ddb1bf0765eda8cd`.
  This offline checksum is not an original runner seal (`receipt_digest` is absent).
  Neither #1891 nor any historical receipt is changed by this delivery.

## Assumption table

Values below are historical receipt observations, not newly provisioned inputs.
The seven actor rows all refer to the tenant below. Principal responses establish
recorded role/tenant claims, not invitation provenance or current authorization.

| parameter | assumed value | rationale | flag |
| --- | --- | --- | --- |
| Release | dev-admin at `11e0c13acce2537810f673acd382f4ea431b039e` | Limit observations to the recorded Dev build, not the current deployment. | SIMULATED |
| Tenant | `d4fe5181-da2c-5438-bd12-230036ea6f59` | Bind the seven recorded principals to one seeded tenant. | SIMULATED |
| Store population | 15 stores | Bound the historical operations readback; not authoritative production data. | SIMULATED |
| `sim-ops-mgr` | operations_manager | Preserve the recorded principal scope for comparison with invite records. | SIMULATED |
| `sim-pricing-mgr` | marketing_manager, pricing_manager | Preserve the recorded principal scope; combined roles do not permit self-approval. | SIMULATED |
| `sim-expansion-user` | expansion_user | Preserve the recorded principal scope for comparison with invite records. | SIMULATED |
| `sim-site-reviewer` | site_reviewer | Preserve the recorded principal scope for comparison with invite records. | SIMULATED |
| `sim-exec-approver` | executive | Preserve the recorded principal scope; not proof of a distinct second approver. | SIMULATED |
| `sim-franchisee-s1` | franchisee | Preserve the recorded principal scope; own/foreign store observations appear below. | SIMULATED |
| `sim-viewer-denied` | operator_viewer | Preserve the recorded denied principal scope for comparison with invite records. | SIMULATED |
| Model versions and history snapshot | Unknown | Require versioned source and model readback before reuse. | SIMULATED |

All seven actors record login `303`, principal `200`, `is_platform_admin=false`,
and `/api/v1/operator/users` `403`; their subject IDs are distinct. The foreign
probe tenant is recorded as `e34f2117-de4b-478c-82fd-13c4ef428d42`.
A probe labeled `foreign_*` or `cross_tenant_or_missing_probe` returning `404`
does not by itself prove an existing foreign-tenant record was tested.

## Historical SIMULATED observations versus evidence completeness

The receipt has **no** overall `summary` and **no** per-journey `status` fields.
Only operations and franchise have `passed=true`; the other four omit `passed`
(they do not record `passed=false`). Every assessment below is **BLOCKED** for
missing evidence, not a rewrite of those fields or a new runner/gate result.

| Journey | Evidence assessment | Recorded HTTP / readback observations | Recorded denial / isolation probes; remaining journey-specific gap |
| --- | --- | --- | --- |
| operations | BLOCKED | `read_issues_status=200` (15 stores, 27 issues), `triage_write=200`, `readback=200`, `issue_status=triaged`; historical `passed=true` | `denied_write=403`, `cross_tenant_or_missing_probe=404`. Issue `ISS-FC-forecast-alert-7137050a-4667-5a7b-9f3c-a1a5d8a4867e`; no correlated durable audit readback. |
| growth | BLOCKED | `plans_list_before=200`, `create_plan=201`, `simulate_plan=200`, `optimize_plan=422`, `submit_plan=422`, `approve_plan=403`, `readback_plan=200` (`simulated`), `create_campaign=201`, `adlift_job=202`, `adlift_job_read=200` (`succeeded`, one report), `adlift_report_read=404`; `passed` absent | `denied_plan_submit=403`, `foreign_plan_probe=404`. Self-approval correctly refused (`PRICEOPS_APPROVAL_SEPARATION_REQUIRED`); no distinct pricing approver, bound campaign revision/data version, actual job ID or report readback. |
| expansion | BLOCKED | `create_scenario=201`, `solve_scenario=500`, `submit_scenario=422`, `readback_scenario=200`, `network_rebalance=200` (zero stores); `passed` absent | `denied_expansion_user_netplan=403`, `denied_pricing_mgr_netplan=403`, `foreign_scenario_probe=404`. Solve correlation `cb738a44-bc2a-41df-9fc3-34e8468416ee`; no successful solve, model/solver version values, disclosure or distinct named approval. Root cause is not established by the HTTP error alone. |
| governance | BLOCKED | `snapshot=200` (3.351s), `evidence_package_export=403`, `evidence_packages_readback=200` (3.682s); `passed` absent | `denied_decision=403`, `denied_export=403`, `foreign_approval_probe=404`. No successful business approval/decision or export; require authorized auditor/compliance_officer for export, not operations_manager. |
| franchise | BLOCKED | `read_own_store=200`, `report_write=200`, `readback_status=200`, `readback_found_report=true`; historical `passed=true` | `foreign_store_denied=403`, `denied_write=403`. Own store `43c5bb03-30ac-5d75-8e5d-25144f1c06e8`, foreign store `dd3f0382-bb6c-595d-991c-7472ee5290a6`, report `FR-C3A0888D`; no correlated durable audit readback. |
| intake | BLOCKED | `operator_intake_list=200`, `manual_submit=503`, `blocked_source_probe=503`, both readbacks `null`; `passed` absent | `denied_write=403 ROLE_DENIED`, `foreign_intake_probe=404`. Both submissions say `CANONICAL_AUDIT_UNAVAILABLE`; no successful canonical persistence or blocked-source policy outcome is proved by this availability failure. |

### Common missing evidence and provenance limits

- **Browser:** seven `ui_checks` say `passed=true`, no page errors; six workspace
  loads return `200`, `/operator/users` returns `404`. They capture route/title/body
  length only, not COVERAGE selectors, browser business actions, persistence or
  audit assertions. Do not count these seven route checks as seven E2E successes.
- **Audit:** all six journeys lack `audit_refs`. `recent_audit_events_count=2419`
  and fifteen listed authentication/authorization types are not per-write event
  IDs, tenant/subject/record bindings, delivery integrity or durable audit readback.
  Response `keys` naming `auditEvent`/`audit_event_id` are not their values.
- **Invitations:** receipt has no verified operator invitation/acceptance trail.
  The separate `21be48827:.github/scripts/seed_dev_stage3_actors_driver.py` contains
  direct SQL writes to accounts, credentials, roles and scopes. Code presence
  proves neither execution nor the seven accounts' origin. Actual provisioning
  provenance is **unknown**. Exclude that driver as a provisioning path; require
  existing operator invite API and acceptance records tied to every subject/tenant.
- **Versions/bindings:** recorded API/web release SHA is
  `11e0c13acce2537810f673acd382f4ea431b039e`, profile `dev-admin`, manifest
  `sha256:9cc5d8e142a7f3fb09ee7cc41f66f038f9ab6fe09b6bf382d3b91f4073361651`.
  These are historical reported identities, not current deployment verification.
  Actual model/solver/feature versions, history snapshot, AdLift job ID,
  `campaign_configuration_revision`, `declared_data_version` and registry provenance
  are **unknown**: field names in `keys` do not provide version or identity values.
- **Reproduction/admission:** original SIMULATED command argv, runner identity,
  terminal exit code, sealed receipt digest, signed scope and gate evaluation are
  absent/unknown. README separately reports a canonical runner `NOT_ADMITTED`
  receipt with exit `1`; that is not the exit code of this SIMULATED run. Historical
  memory/BFF-timeout and backlog root-cause claims in the narrative require their
  own contemporaneous logs; this checksum does not verify them.

## Reproducible offline check

Executed with Python 3 and Git only, no imports of product code, requests, browser,
worker, gate execution or test suite. Source files were read using `git show`
without JSON reserialization before hashing. Run from the repository root; the
fixed Dev SHA keeps the comparison reproducible if `origin/dev` later advances.
The code also checks the eleven table rows in this document.

```python
import hashlib
import json
import subprocess
from pathlib import Path

H = "65db5e7488167d593406cf55ed221f140ed033e6"
D = "4c4937e8fa0340b4c05d348272d678afba6faa45"
B = "1f56e966be5d0da9a244e236a2318cc073cea444"
R = "docs/evidence/runtime/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/"
P = "docs/evidence/human-decisions/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/SIMULATED_ASSUMPTIONS.md"

def show(ref, path, expected=0):
    p = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True)
    assert p.returncode == expected, (ref, path, p.returncode, p.stderr)
    return p.stdout

for ref in (D, B):
    for path in (P, R + "SIMULATED_ASSUMPTIONS.md", R + "README.md",
                 R + "sim-six-journeys-receipt.json"):
        show(ref, path, expected=128)
print("comparison: dev/base files absent; 8 git show exits=128 (expected)")
for name in ("SIMULATED_ASSUMPTIONS.md", "README.md"):
    assert show(H, R + name)
print("historical narratives: 2 git show exits=0")
raw = show(H, R + "sim-six-journeys-receipt.json")
digest = hashlib.sha256(raw).hexdigest()
assert digest == "e4071896dab8e4535337924e40985723c3d1be34a410e2a0ddb1bf0765eda8cd"
r = json.loads(raw)
assert r["flag"] == "SIMULATED"
assert r["executed_at"] == "2026-12-09T13:07:42.829222+00:00"
assert r["run_tag"] == "sim3-20261209T130446Z-612919"
tenant = "d4fe5181-da2c-5438-bd12-230036ea6f59"
roles = {
    "sim-ops-mgr": ["operations_manager"],
    "sim-pricing-mgr": ["marketing_manager", "pricing_manager"],
    "sim-expansion-user": ["expansion_user"],
    "sim-site-reviewer": ["site_reviewer"],
    "sim-exec-approver": ["executive"],
    "sim-franchisee-s1": ["franchisee"],
    "sim-viewer-denied": ["operator_viewer"],
}
assert r["sim_tenant_id"] == tenant
assert r["foreign_tenant_id"] == "e34f2117-de4b-478c-82fd-13c4ef428d42"
assert set(r["actors"]) == set(roles)
assert len({a["subject_id"] for a in r["actors"].values()}) == 7
for name, expected in roles.items():
    a = r["actors"][name]
    assert a["tenant_id"] == tenant and a["roles"] == expected
    assert a["is_platform_admin"] is False
    assert (a["login_status"], a["principal_status"], a["operator_users_status"]) == (303, 200, 403)
assert r["all_actors_non_admin"] is True and r["all_actors_operator_users_403"] is True
release = r["release_identity"]
sha = "11e0c13acce2537810f673acd382f4ea431b039e"
assert release["release_sha"] == release["web_release_sha"] == sha
assert release["release_profile"] == release["web_release_profile"] == "dev-admin"
assert release["manifest_digest"] == release["web_manifest_digest"] == "sha256:9cc5d8e142a7f3fb09ee7cc41f66f038f9ab6fe09b6bf382d3b91f4073361651"
expected_rows = [("Release", f"dev-admin at `{sha}`"), ("Tenant", f"`{tenant}`"),
                 ("Store population", "15 stores")]
expected_rows += [(f"`{name}`", ", ".join(value)) for name, value in roles.items()]
expected_rows += [("Model versions and history snapshot", "Unknown")]
section = Path(P).read_text().split("## Assumption table\n", 1)[1].split("## Historical", 1)[0]
rows = [line.split("|")[1:-1] for line in section.splitlines() if line.startswith("| ")][2:]
assert len(rows) == 11
for cells, (parameter, value) in zip(rows, expected_rows):
    assert len(cells) == 4
    assert [cell.strip() for cell in cells[:2]] == [parameter, value]
    assert cells[2].strip() and cells[3].strip() == "SIMULATED"
http = {
    "operations": {"read_issues_status": 200, "denied_write": 403, "triage_write": 200, "readback": 200, "cross_tenant_or_missing_probe": 404},
    "growth": {"plans_list_before": 200, "create_plan": 201, "denied_plan_submit": 403, "simulate_plan": 200, "optimize_plan": 422, "submit_plan": 422, "approve_plan": 403, "readback_plan": 200, "foreign_plan_probe": 404, "create_campaign": 201, "adlift_job": 202, "adlift_job_read": 200, "adlift_report_read": 404},
    "expansion": {"denied_expansion_user_netplan": 403, "denied_pricing_mgr_netplan": 403, "create_scenario": 201, "solve_scenario": 500, "submit_scenario": 422, "readback_scenario": 200, "network_rebalance": 200, "foreign_scenario_probe": 404},
    "governance": {"snapshot": 200, "denied_decision": 403, "denied_export": 403, "evidence_package_export": 403, "evidence_packages_readback": 200, "foreign_approval_probe": 404},
    "franchise": {"read_own_store": 200, "foreign_store_denied": 403, "denied_write": 403, "report_write": 200, "readback_status": 200},
    "intake": {"denied_write": 403, "manual_submit": 503, "blocked_source_probe": 503, "operator_intake_list": 200, "foreign_intake_probe": 404},
}
j = r["journeys"]
assert set(j) == set(http)
for name, checks in http.items():
    row = j[name]
    for key, status in checks.items():
        actual = row[key]["status"] if isinstance(row[key], dict) else row[key]
        assert actual == status, (name, key, actual)
    assert "status" not in row and "audit_refs" not in row
    if name in ("operations", "franchise"):
        assert row["passed"] is True
    else:
        assert "passed" not in row
assert j["operations"]["store_count"] == 15 and j["operations"]["issue_count"] == 27
assert j["operations"]["readback"]["issue_status"] == "triaged"
assert j["growth"]["readback_plan"]["plan_status"] == "simulated"
assert j["growth"]["adlift_job_read"]["job_status"] == "succeeded"
assert j["growth"]["adlift_job_read"]["reports_count"] == 1
assert j["growth"]["approve_plan"]["detail"]["code"] == "PRICEOPS_APPROVAL_SEPARATION_REQUIRED"
assert j["expansion"]["network_rebalance"]["store_count"] == 0
assert "cb738a44-bc2a-41df-9fc3-34e8468416ee" in j["expansion"]["solve_scenario"]["detail"]
assert j["franchise"]["own_store_id"] == "43c5bb03-30ac-5d75-8e5d-25144f1c06e8"
assert j["franchise"]["foreign_store_id"] == "dd3f0382-bb6c-595d-991c-7472ee5290a6"
assert j["franchise"]["report_id"] == "FR-C3A0888D" and j["franchise"]["readback_found_report"] is True
for key in ("manual_submit", "blocked_source_probe"):
    assert j["intake"][key]["detail"] == "CANONICAL_AUDIT_UNAVAILABLE"
assert j["intake"]["manual_readback"] is None and j["intake"]["blocked_source_readback"] is None
assert not {"command", "summary", "receipt_digest"}.intersection(r)
assert r["recent_audit_events_count"] == 2419
assert len(r["recent_audit_event_types"]) == 15
assert set(r["recent_audit_event_types"]) == {"security.authentication", "security.authorization"}
assert len(r["ui_checks"]) == 7
assert [u["check"] for u in r["ui_checks"]] == [*http, "denied_users_boundary"]
for u in r["ui_checks"]:
    assert u["passed"] is True and u["page_errors"] == []
    assert u["http_status"] == (404 if u["check"] == "denied_users_boundary" else 200)
print("receipt git show exit=0; sha256=" + digest)
print("actors=7; distinct subjects=7; tenant/roles/non-admin/denials match")
print("assumption rows=11; columns=4; all flags=SIMULATED")
print(f"journeys=6; HTTP observations={sum(map(len, http.values()))}; all match")
print("historical passed=true: operations,franchise; other four passed absent")
print("summary/command/receipt_digest absent; audit_refs absent for all six; UI route claims=7")
print("offline evidence assessment only: all six BLOCKED; overall BLOCKED")
```

Command used to extract and execute the Python block above (scratch files only):

```bash
python3 -c 'import os; from pathlib import Path; p=Path("docs/evidence/human-decisions/ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/SIMULATED_ASSUMPTIONS.md"); code=p.read_text().split("```python\n",1)[1].split("\n```",1)[0]; Path(os.environ["ORCH_SCRATCH_DIR"], "verify_assumptions.py").write_text(code+"\n")'
python3 "$ORCH_SCRATCH_DIR/verify_assumptions.py" > "$ORCH_SCRATCH_DIR/verify_assumptions.log" 2>&1
rc=$?
printf 'offline verification exit=%s\n' "$rc"
```

Extraction exited `0`; the original Python process terminal receipt was
`offline verification exit=0`. The log was read after completion, and its bytes
were compared with this transcript (match, exit `0`). `git diff --check` exited `0`.

Recorded local result (2026-12-13):

```text
comparison: dev/base files absent; 8 git show exits=128 (expected)
historical narratives: 2 git show exits=0
receipt git show exit=0; sha256=e4071896dab8e4535337924e40985723c3d1be34a410e2a0ddb1bf0765eda8cd
actors=7; distinct subjects=7; tenant/roles/non-admin/denials match
assumption rows=11; columns=4; all flags=SIMULATED
journeys=6; HTTP observations=42; all match
historical passed=true: operations,franchise; other four passed absent
summary/command/receipt_digest absent; audit_refs absent for all six; UI route claims=7
offline evidence assessment only: all six BLOCKED; overall BLOCKED
```

The Python process exited **0** (offline consistency only); the expected `git show`
`128` results denote missing paths, not a live failure/success. Recovery workspace
`git rev-parse HEAD` and draft SHA-256 calculation also exited `0`. No pytest,
Playwright, live runner or `check_live_e2e_gate` execution was performed for this task.

## Parent-card reconnection and outstanding acceptance

#1922's merged offline regression remains intact at
`tests/e2e/test_live_journey_evidence_coverage.py`. Its existing integration is
`run_journeys -> verify_receipt -> evaluate_gate`, using
`tests/e2e/test_live_business_journeys.py` doubles. It distinguishes optimistic
producer status claims from missing per-journey/audit evidence. It is not new live
proof; this document neither duplicates that verifier nor upgrades #1891's claims.
The actual full-profile gate reports `NOT_ADMITTED` for a narrowed profile;
**BLOCKED here is an offline completeness assessment**, not that gate's output.

Per the parent card's 2026-12-13 handback, a future SIMULATED Dev collection remains
conditional on Dev restoration, exact deployed inclusion of #1895, #1896 and #1910,
and existing bounded admission. This task did not verify those deployment facts.
Keep the existing runner, COVERAGE selectors and `check_live_e2e_gate` entry points;
do not weaken admission, add a scratch runner, or substitute dev-admin for full
acceptance. Retain all of the following:

- Only the admitted SIMULATED Dev tenant; invite-provisioned business actors,
  independent pricing maker/approver, distinct NetPlan proposer/approver, authorized
  audit export role and same-tenant SIMULATED records_manager retention policy.
- Campaign revision/data version binding, AVM-backed
  `/operator/network-rebalance/stores/{id}/netplan/solve`, healthy drained audit
  backlog, durable per-write/audit readbacks, source-policy restrictions and tenant,
  role and store isolation. Never treat intake `503` as a source-policy success.
- Exact model/job/snapshot/registry identities; model-related journeys and final
  acceptance still need `ODP-PRODUCTION-MODEL-REGISTRY-001` readback. Unknowns stay open.
- Original full-profile candidate/admission, authoritative real-data/source/model
  obligations and brand/format/lease/structural acceptance remain distinct from
  SIMULATED results. No production/staging deployment, external automation,
  source activation, model promotion or scope expansion is authorized here.
- Browser -> API -> durable persistence/worker -> audit verification and named
  Product Owner, ML Risk and business acceptance signatures remain with humans;
  parent closeout and Antigravity2 independent review remain outstanding.

Only this assumptions document is submitted to Codex for independent review.
The parent #1891 candidate, rejection history and original receipts remain unchanged.
