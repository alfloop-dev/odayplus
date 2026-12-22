"""Hold the 2026-10-03 truth reconciliation of the requirement manifest.

`ODP-REMEDIATION-TRUTH-RECONCILIATION-001` corrected four member records that
still said "absent / to be implemented" after the implementation had merged,
and corrected the `ODP-SA-06` provenance record that said the source bytes
could not be found while they sat in a ZIP at the repository root.

2026-10-15: ADJUST's separate operational question was answered by the human
approval issued on 2026-10-09 (#1446). Pin that receipt and the lawful engineering
transition instead of preserving the now-stale claim that no confirmation exists.
The four implementation/live gaps above and all release gates stay independent.

2026-12-01: the owner (蔡尚志) ruled CDC a time-bounded waiver (archived canonical
task HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001, item 5, expiry 2027-03-01).
``ODP-FR-INT-001::CDC`` is therefore accepted as ``DECIDED`` -- but only with the
exact recorded ruling, with its 2026-10-03 ``BLOCKED_BY_EVIDENCE`` record kept
verbatim in history, and with its live evidence list still named. The waiver
does not verify live CDC, so ``VERIFIED`` is still refused; EVENT and every other
member keep their original rule.

2026-12-09 (ODP-STRUCTURAL-REGISTRY-WRITEBACK-261209): SITE-001 BRAND_TRANSFER /
FORMAT_CONVERSION and NET-002 LEASE merged on SIMULATED inputs only (PR #1802, #1803,
#1804), so they are satisfied as code and still BLOCKED_BY_EVIDENCE. The owner decided
Open Decisions section 8 as a requirement amendment, so FCT-004 ROOT_CAUSE_CANDIDATE
is absent and DECIDED. Each keeps its preserved shape below; none may become VERIFIED.

Each correction can go wrong in two directions, and this module pins both:

* **Back to stale.** A member flipped back to ``absent`` or to its old
  ``IMPLEMENTATION_READY`` / ``OPEN`` state, or the provenance record set back to
  "not found", would re-publish a claim the merged tree contradicts.
* **Past the evidence.** A symbol existing is code delivery, not run-time
  acceptance. None of the four members has a live receipt, so none may be
  ``VERIFIED``; the found SA-06 bytes are a ``draft-for-review`` document, so
  finding them is not ratification.

The expectations below are written independently of the manifest -- merge
SHAs, symbols, the ZIP member's SHA-256 recomputed from the bytes -- so the
test cannot pass merely by comparing the JSON with a copy of itself. The source
bytes are not read from the working tree: each provenance record's
``location`` names an immutable commit, and the ZIP is read from that commit's
tree, so a record pointing at a ref that does not exist, or at one other than
the ref it says it was located at, is refused. The negative tests mutate a copy
of the live manifest (or the bytes a ref yields) and require
:func:`reconciliation_violations` to refuse it.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import io
import json
import re
import subprocess
import zipfile
from collections.abc import Callable
from datetime import date
from functools import cache
from itertools import pairwise
from typing import Any

import pytest

from delivery_toolchain.governance.check_requirement_members import (
    MANIFEST_PATH,
    REPO_ROOT,
    WAIVER_SIGNAL_FIELDS,
    check,
    resolve,
    validate_transition,
)
from delivery_toolchain.governance.check_requirement_members import main as check_main

ZIP_PATH = REPO_ROOT / "oday_plus_batch_02_sa_documents.zip"
# The commit the bytes were located at on 2026-10-03 (dev after PR #1395).
SA06_LOCATED_REF = "1b14b276447a7778f1dad1045ced1a5bd6abe01e"
NONEXISTENT_REF = "0123456789abcdef0123456789abcdef01234567"
LOCATION_PATTERN = re.compile(
    r"^github://alfloop-dev/odayplus@(?P<ref>[0-9a-f]{40})/(?P<container>[^!#]+)!(?P<member>[^#]+)(?:#L(?P<line>\d+))?$"
)
SA06_MEMBER = "ODP-SA-06_FUNCTIONAL_REQUIREMENTS_SPECIFICATION.md"
SA06_SHA256 = "43dad7bf171a5e80511a01fd289bf2132c060e08c27799dcd8f91f86fb2073ec"
AVM001_LINE = 104
AVM001_ROW_PREFIX = (
    "| `ODP-FR-AVM-001` | 系統必須整合 GM_TTM、GM_FWD、折舊、資產、租約與正常化調整。"
)
HISTORICAL_OBSERVED_REF = "75d25f653aa12c21a3f9627f29af2ed4def73153"
CDC_KEY = ("ODP-FR-INT-001", "CDC")
# The last manifest carrying CDC's 2026-10-03 BLOCKED_BY_EVIDENCE record as the
# live disposition (the frozen evidence base of ODP-INT001-CDC-WAIVER-261201).
CDC_PRIOR_RECORD_REF = "206dca5b850487a4935b4476d3b4ddadcc87cf6f"
# The 2026-12-01 ruling, written independently of the manifest.
CDC_WAIVER = {
    "formal_decision_ref": (
        "docs/evidence/ODP_INT001_CDC_DISPOSITION_2026-09-03.md#int001-cdc-waiver-2026-12-01"
    ),
    "decider": "蔡尚志 (負責人 / Owner)",
    "decision_date": "2026-12-01",
    "risk_owner": "蔡尚志 (負責人 / Owner)",
    "expiry": "2027-03-01",
}
CDC_DECISION_ANCHOR = '<a id="int001-cdc-waiver-2026-12-01"></a>'
CDC_EVIDENCE_DOC = REPO_ROOT / "docs" / "evidence" / "ODP_INT001_CDC_DISPOSITION_2026-09-03.md"
GOVERNANCE_DOC = REPO_ROOT / "docs" / "governance" / "ODP_REQUIREMENT_DISPOSITIONS.md"
PROVENANCE_DOC = REPO_ROOT / "docs" / "evidence" / "ODP_SPEC_SOURCE_PROVENANCE_2026-09-03.md"
ADJUST_APPROVAL_REF = "c0c8c8226acaab3cbe8bb76e79f01e5e6694abb3"
ADJUST_APPROVAL_PATH = (
    "docs/evidence/human-decisions/HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001/"
    "requirement-disposition-approval-receipt.json"
)
ADJUST_APPROVAL_SHA256 = "cecb881659ba0f3542a99af63fcce48317cdbabe4756cc9109b6349b2c4e5be0"
ADJUST_CONFIRMATION_REF = {
    "issue": "https://github.com/alfloop-dev/odayplus/issues/1446",
    "receipt": f"github://alfloop-dev/odayplus@{ADJUST_APPROVAL_REF}/{ADJUST_APPROVAL_PATH}",
    "sha256": ADJUST_APPROVAL_SHA256,
}

# (requirement, member) -> what the merged tree actually delivers.
#   symbol: importable dotted path, then attribute chain.
#   evidence: the manifest reference the checker resolves.
#   merge: the merge commit that delivered it, which must be an ancestor of HEAD.
#   stale_state: the state the record carried before the correction.
RECONCILED: dict[tuple[str, str], dict[str, Any]] = {
    ("ODP-FR-LH-005", "PREDICTION_DRIFT"): {
        "module": "modules.learninghub.application.release",
        "attrs": ("LearningHubService", "monitor_prediction_drift"),
        "evidence": "modules/learninghub/application/release.py::LearningHubService.monitor_prediction_drift",
        "merge": "0cbc5330f6a076344d2dff32370dedae5b82da4a",
        "stale_state": "IMPLEMENTATION_READY",
    },
    ("ODP-FR-AVM-001", "DEPRECIATION"): {
        "module": "modules.avm.domain.valuation",
        "attrs": ("calculate_depreciation",),
        "evidence": "modules/avm/domain/valuation.py::calculate_depreciation",
        "merge": "898c192d59b0e39d51844b8596d952104771b6d8",
        "stale_state": "IMPLEMENTATION_READY",
    },
    ("ODP-FR-INT-001", "EVENT"): {
        "module": "apps.data_platform.definitions",
        "attrs": ("scoped_cdc_device_log_sensor",),
        "evidence": "apps/data_platform/definitions.py::scoped_cdc_device_log_sensor",
        "merge": "dc0eb370b29e50f2fc916e008bdab3d08e0a3ddc",
        "stale_state": "OPEN",
    },
    ("ODP-FR-INT-001", "CDC"): {
        "module": "apps.data_platform.cdc",
        "attrs": ("ScopedCdcAdapter",),
        "evidence": "apps/data_platform/cdc.py::ScopedCdcAdapter",
        "merge": "dc0eb370b29e50f2fc916e008bdab3d08e0a3ddc",
        "stale_state": "OPEN",
    },
}

# Real human/live gaps the reconciliation must not have touched, with the shape
# each must keep. A green offline test or a decided H07/H08 does not close them.
PRESERVED_GAPS: dict[tuple[str, str], tuple[str, str]] = {
    ("ODP-FR-SHARED-001", "PARTIAL"): ("absent", "BLOCKED_BY_EVIDENCE"),
    ("ODP-FR-SITE-001", "BRAND_TRANSFER"): ("satisfied", "BLOCKED_BY_EVIDENCE"),
    ("ODP-FR-SITE-001", "FORMAT_CONVERSION"): ("satisfied", "BLOCKED_BY_EVIDENCE"),
    ("ODP-FR-NET-002", "LEASE"): ("satisfied", "BLOCKED_BY_EVIDENCE"),
    ("ODP-FR-FCT-004", "ROOT_CAUSE_CANDIDATE"): ("absent", "IMPLEMENTATION_READY"),
    ("ODP-FR-NET-002", "SEQUENCING"): ("absent", "DECIDED"),
}


def _load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


# (commit, path) -> the blob's bytes, or None when the commit or path does not resolve.
BlobReader = Callable[[str, str], "bytes | None"]


@cache
def git_blob_at(ref: str, path: str) -> bytes | None:
    """The bytes of *path* in commit *ref*, if *ref* is a commit in this history."""

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, check=False)

    if git("cat-file", "-e", f"{ref}^{{commit}}").returncode != 0:
        return None
    if git("merge-base", "--is-ancestor", ref, "HEAD").returncode != 0:
        return None
    shown = git("cat-file", "blob", f"{ref}:{path}")
    return shown.stdout if shown.returncode == 0 else None


def _git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _sa06_bytes() -> bytes:
    container = git_blob_at(SA06_LOCATED_REF, ZIP_PATH.name)
    assert container is not None, f"{ZIP_PATH.name} does not resolve at {SA06_LOCATED_REF}"
    with zipfile.ZipFile(io.BytesIO(container)) as archive:
        return archive.read(SA06_MEMBER)


def _member_bytes_at_location(
    record_id: str, artifact: dict[str, Any], read_blob: BlobReader, problems: list[str]
) -> tuple[re.Match[str] | None, bytes | None]:
    """Resolve *artifact*'s ``location`` to the ZIP member bytes at the ref it names."""
    location = str(artifact.get("location", ""))
    parsed = LOCATION_PATTERN.match(location)
    if parsed is None:
        problems.append(f"{record_id} location {location!r} does not name a commit, ZIP and member")
        return None, None
    ref = parsed["ref"]
    if artifact.get("located_ref") != ref:
        problems.append(
            f"{record_id} location ref {ref} is not its located_ref {artifact.get('located_ref')!r}"
        )
    if parsed["container"] != ZIP_PATH.name or parsed["member"] != SA06_MEMBER:
        problems.append(f"{record_id} location {location!r} is not the ZIP member")
    container = read_blob(ref, parsed["container"])
    if container is None:
        problems.append(
            f"{record_id} location ref {ref} does not resolve to {parsed['container']} in this history"
        )
        return parsed, None
    try:
        with zipfile.ZipFile(io.BytesIO(container)) as archive:
            return parsed, archive.read(parsed["member"])
    except (zipfile.BadZipFile, KeyError) as exc:
        problems.append(f"{record_id} location ref {ref} has no readable {parsed['member']}: {exc}")
        return parsed, None


def _member(manifest: dict[str, Any], requirement: str, name: str) -> dict[str, Any]:
    for entry in manifest["requirements"]:
        if entry["id"] == requirement:
            for member in entry["members"]:
                if member["name"] == name:
                    return member
    raise AssertionError(f"{requirement}::{name} missing from manifest")


@cache
def _adjust_approval_bytes() -> bytes | None:
    # This human receipt is on the independently published dev base, which need
    # not be an ancestor of the feature head. Read that exact immutable commit;
    # neither working-tree bytes nor a moving branch can supply the authority.
    result = subprocess.run(
        ["git", "cat-file", "blob", f"{ADJUST_APPROVAL_REF}:{ADJUST_APPROVAL_PATH}"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _adjust_confirmation_violations(
    manifest: dict[str, Any], approval_bytes: bytes | None
) -> list[str]:
    where = "ODP-FR-INTV-006::ADJUST"
    problems: list[str] = []
    member = _member(manifest, "ODP-FR-INTV-006", "ADJUST")
    disposition = member.get("disposition") or {}
    if (member.get("status"), disposition.get("state")) != ("satisfied", "VERIFIED"):
        problems.append(f"{where} regressed despite the recorded operational confirmation")
    if disposition.get("operational_confirmation_ref") != ADJUST_CONFIRMATION_REF:
        problems.append(f"{where} lost its independently pinned operational confirmation reference")
    if approval_bytes is None or hashlib.sha256(approval_bytes).hexdigest() != ADJUST_APPROVAL_SHA256:
        problems.append(f"{where} operational confirmation bytes are missing or differ from #1446")
    history = disposition.get("history") or []
    states = [h.get("state") for h in history] + [disposition.get("state")]
    if (
        states != ["BLOCKED_BY_EVIDENCE", "IMPLEMENTATION_READY", "VERIFIED"]
        or disposition.get("previous_state") != "IMPLEMENTATION_READY"
        or any(not validate_transition(a, b) for a, b in pairwise(states))
    ):
        problems.append(f"{where} lost its lawful evidence-to-implementation transition")
    if not history or not all(
        history[0].get(field)
        for field in ("note", "evidence_needed", "evidence_owner", "next_review_date", "rationale")
    ):
        problems.append(f"{where} lost the original operational gap history")
    if any(disposition.get(field) for field in WAIVER_SIGNAL_FIELDS):
        problems.append(f"{where} operational confirmation became a waiver")
    return problems


@cache
def _cdc_prior_blocked_record() -> dict[str, Any] | None:
    raw = git_blob_at(CDC_PRIOR_RECORD_REF, str(MANIFEST_PATH.relative_to(REPO_ROOT)))
    if raw is None:
        return None
    return _member(json.loads(raw), *CDC_KEY)["disposition"]


def _cdc_waiver_violations(
    disposition: dict[str, Any], prior: dict[str, Any] | None
) -> list[str]:
    """Accept CDC's DECIDED state only as the exact 2026-12-01 ruling over its kept history."""
    where = f"{CDC_KEY[0]}::{CDC_KEY[1]}"
    state = disposition.get("state")
    if state == "BLOCKED_BY_EVIDENCE":
        return [f"{where} lost its recorded 2026-12-01 DECIDED waiver"]
    if state != "DECIDED":
        return [
            f"{where} disposition is {state!r}; code without a live receipt must stay "
            "BLOCKED_BY_EVIDENCE or under its recorded 2026-12-01 DECIDED waiver"
        ]
    problems: list[str] = []
    for field, expected in CDC_WAIVER.items():
        if disposition.get(field) != expected:
            problems.append(
                f"{where} waiver {field} is {disposition.get(field)!r}, "
                f"not the recorded 2026-12-01 ruling {expected!r}"
            )
    for field in ("scope", "reopen_trigger"):
        if not str(disposition.get(field, "")).strip():
            problems.append(f"{where} waiver names no {field}")
    history = disposition.get("history") or []
    tip = history[-1] if history else {}
    if disposition.get("previous_state") != "BLOCKED_BY_EVIDENCE" or tip.get("state") != (
        "BLOCKED_BY_EVIDENCE"
    ):
        problems.append(f"{where} waiver does not follow its BLOCKED_BY_EVIDENCE history")
    if prior is None:
        problems.append(f"{where} prior BLOCKED_BY_EVIDENCE record is unreadable at {CDC_PRIOR_RECORD_REF}")
    else:
        # The 2026-10-03 history entry absorbs the disposition it described, field for field.
        prior_history = prior.get("history") or []
        kept = {**(prior_history[-1] if prior_history else {}), **prior}
        kept.pop("history")
        for field, value in kept.items():
            if tip.get(field) != value:
                problems.append(f"{where} BLOCKED_BY_EVIDENCE history lost its {field} verbatim")
        if history[:-1] != prior_history[:-1]:
            problems.append(f"{where} rewrote its history before the BLOCKED_BY_EVIDENCE record")
    if disposition.get("evidence_needed") != (prior or {}).get("evidence_needed"):
        problems.append(f"{where} waiver dropped the live evidence still required for a live claim")
    return problems


def reconciliation_violations(
    manifest: dict[str, Any], read_blob: BlobReader = git_blob_at
) -> list[str]:
    """Every way *manifest* contradicts the merged tree or overstates the evidence.

    The SA-06 bytes are whatever *read_blob* yields for the commit and path each
    provenance record's ``location`` declares -- never the working-tree ZIP.
    """
    problems: list[str] = []
    problems.extend(_adjust_confirmation_violations(manifest, _adjust_approval_bytes()))

    for (requirement, name), expected in RECONCILED.items():
        where = f"{requirement}::{name}"
        try:
            member = _member(manifest, requirement, name)
        except AssertionError as exc:
            problems.append(str(exc))
            continue
        if member.get("status") != "satisfied":
            problems.append(f"{where} is {member.get('status')!r} but its implementation merged")
        if member.get("evidence") != expected["evidence"]:
            problems.append(f"{where} evidence {member.get('evidence')!r} is not the merged symbol")
        disposition = member.get("disposition") or {}
        state = disposition.get("state")
        if (
            state == expected["stale_state"]
            and disposition.get("previous_state") != expected["stale_state"]
        ):
            problems.append(f"{where} still carries its stale {state} disposition")
        if (requirement, name) == CDC_KEY:
            problems.extend(_cdc_waiver_violations(disposition, _cdc_prior_blocked_record()))
        else:
            if state != "BLOCKED_BY_EVIDENCE":
                problems.append(
                    f"{where} disposition is {state!r}; code without a live receipt must stay BLOCKED_BY_EVIDENCE"
                )
            if any(str(disposition.get(f, "")).strip() for f in WAIVER_SIGNAL_FIELDS):
                problems.append(f"{where} carries decision fields; nobody ruled on it")
        if not str(disposition.get("evidence_needed", "")).strip():
            problems.append(f"{where} names no remaining live evidence")
        history = disposition.get("history") or []
        if expected["stale_state"] not in {h.get("state") for h in history}:
            problems.append(f"{where} history lost its {expected['stale_state']} entry")
        if expected["merge"] not in json.dumps(member, ensure_ascii=False):
            problems.append(f"{where} does not cite merge {expected['merge']}")

    for (requirement, name), (status, state) in PRESERVED_GAPS.items():
        member = _member(manifest, requirement, name)
        actual = (member.get("status"), (member.get("disposition") or {}).get("state"))
        if actual != (status, state):
            problems.append(
                f"{requirement}::{name} gap changed to {actual}, expected {(status, state)}"
            )

    records = manifest.get("_source_provenance", {}).get("records", {})
    sa06 = records.get("ODP-SA-06", {})
    artifact = sa06.get("source_artifact") or {}
    if (
        artifact.get("member_path") != SA06_MEMBER
        or artifact.get("container_path") != ZIP_PATH.name
    ):
        problems.append("ODP-SA-06 source_artifact does not name the ZIP and member")
    parsed, sa06_bytes = _member_bytes_at_location("ODP-SA-06", artifact, read_blob, problems)
    if parsed is not None and parsed["line"] is not None:
        problems.append("ODP-SA-06 location points at a line, not the whole member")
    if parsed is not None:
        container = read_blob(parsed["ref"], parsed["container"])
        if container is not None:
            if _git_blob_id(container) != artifact.get("container_git_blob"):
                problems.append(
                    "ODP-SA-06 container_git_blob does not match the ZIP at the located ref"
                )
            if hashlib.sha256(container).hexdigest() != artifact.get("container_sha256"):
                problems.append(
                    "ODP-SA-06 container_sha256 does not match the ZIP at the located ref"
                )
    if sa06_bytes is not None:
        actual_sha = hashlib.sha256(sa06_bytes).hexdigest()
        if actual_sha != SA06_SHA256:
            problems.append(
                f"SA-06 bytes hash {actual_sha} differs from the located artifact {SA06_SHA256}"
            )
        if artifact.get("content_sha256") != actual_sha:
            problems.append(
                "ODP-SA-06 source_artifact.content_sha256 does not match the ZIP member bytes"
            )
        if artifact.get("member_size_bytes") != len(sa06_bytes):
            problems.append("ODP-SA-06 member_size_bytes does not match the ZIP member bytes")
    if (artifact.get("front_matter") or {}).get("version") != "0.1.0":
        problems.append("ODP-SA-06 version is not the 0.1.0 read from the bytes")

    avm = records.get("ODP-FR-AVM-001", {})
    avm_artifact = avm.get("source_artifact") or {}
    avm_parsed, avm_bytes = _member_bytes_at_location(
        "ODP-FR-AVM-001", avm_artifact, read_blob, problems
    )
    if avm_artifact.get("line") != AVM001_LINE:
        problems.append("ODP-FR-AVM-001 row is not pinned to its line")
    if avm_parsed is not None and avm_parsed["line"] != str(AVM001_LINE):
        problems.append(f"ODP-FR-AVM-001 location does not point at line {AVM001_LINE}")
    if avm_artifact.get("located_ref") != artifact.get("located_ref"):
        problems.append("ODP-FR-AVM-001 is located at a different ref than its parent ODP-SA-06")
    if avm_bytes is not None:
        lines = avm_bytes.split(b"\n")
        row = lines[AVM001_LINE - 1] if len(lines) >= AVM001_LINE else b""
        if avm_artifact.get("row_text", "").encode("utf-8") != row:
            problems.append("ODP-FR-AVM-001 row_text differs from the source bytes")
        if avm_artifact.get("row_sha256") != hashlib.sha256(row).hexdigest():
            problems.append("ODP-FR-AVM-001 row_sha256 does not match the source row")
        if avm_artifact.get("document_content_sha256") != hashlib.sha256(avm_bytes).hexdigest():
            problems.append("ODP-FR-AVM-001 is not bound to the SA-06 document hash")

    for record_id, record in (("ODP-SA-06", sa06), ("ODP-FR-AVM-001", avm)):
        canonical = record.get("canonical_source") or {}
        if record.get("status") != "BLOCKED_BY_EVIDENCE" or canonical.get("ratified") is not False:
            problems.append(f"{record_id} claims ratification that no authority record supports")
        if canonical.get("ratification_evidence") is not None:
            problems.append(f"{record_id} cites ratification evidence")
        if any(
            canonical.get(k) is None
            for k in ("version", "location", "content_sha256")
            if k in canonical
        ):
            problems.append(f"{record_id} still records the bytes as not found")
        if (
            "not found" in str(canonical.get("blocked_reason", "")).lower()
            or "neither expected path" in str(canonical.get("blocked_reason", "")).lower()
        ):
            problems.append(f"{record_id} blocked_reason still says the bytes were not found")
        history = record.get("history") or []
        if not any(h.get("observed_ref") == HISTORICAL_OBSERVED_REF for h in history):
            problems.append(f"{record_id} lost its 2026-09-03 observation")

    return problems


# --------------------------------------------------------------------- positive


def test_the_live_manifest_has_no_reconciliation_violation() -> None:
    assert reconciliation_violations(_load_manifest()) == []


def test_adjust_confirmation_is_the_pinned_human_operational_answer() -> None:
    raw = _adjust_approval_bytes()
    assert raw is not None
    assert hashlib.sha256(raw).hexdigest() == ADJUST_APPROVAL_SHA256
    receipt = json.loads(raw)
    assert receipt["decision"] == "approved"
    assert receipt["approved_by"]["principal_id"] == "github:169176954"
    confirmation = receipt["decisions"]["ODP-ADJUST-OPERATIONAL-CONFIRMATION"]
    assert confirmation["requirement_ref"] == "ODP-FR-INTV-006::ADJUST"
    assert confirmation["operational_practice"] == "stop_plus_recreate"
    assert confirmation["decision_date"] == "2026-10-09"
    assert confirmation["applicable_scope"] == "全部門市、全部介入類型"
    assert confirmation["authority"] == {"operations_lead": "蔡尚志", "product_lead": "蔡尚志"}
    member = _member(_load_manifest(), "ODP-FR-INTV-006", "ADJUST")
    assert resolve(REPO_ROOT, member["evidence"]) is None


def test_adjust_keeps_the_prior_evidence_gap_verbatim() -> None:
    raw = git_blob_at(
        "8e5872544bff88d421a1923c7957ca6b12429ce2",
        str(MANIFEST_PATH.relative_to(REPO_ROOT)),
    )
    assert raw is not None
    old = _member(json.loads(raw), "ODP-FR-INTV-006", "ADJUST")
    history = _member(_load_manifest(), "ODP-FR-INTV-006", "ADJUST")["disposition"]["history"]
    for field, value in old["disposition"].items():
        assert history[0][field] == value, field
    assert old["note"] in history[0]["note"]


def test_the_located_ref_is_the_independently_pinned_commit() -> None:
    records = _load_manifest()["_source_provenance"]["records"]
    for record_id in ("ODP-SA-06", "ODP-FR-AVM-001"):
        assert records[record_id]["source_artifact"]["located_ref"] == SA06_LOCATED_REF, record_id


def test_the_live_manifest_passes_the_governance_checker() -> None:
    # The FCT-004 amendment is dated 2026-12-09 (the CDC ruling 2026-12-01); an earlier
    # reference date would see it as future-dated.
    failures, _ = check(REPO_ROOT, MANIFEST_PATH, reference_date=date(2026, 12, 9))
    assert failures == [], "\n".join(f.describe() for f in failures)


def test_the_checker_cli_passes_on_the_latest_decision_date(capsys: pytest.CaptureFixture[str]) -> None:
    assert check_main(["--reference-date", "2026-12-09"]) == 0
    assert "Requirement member checks passed" in capsys.readouterr().out


def test_the_checker_cli_refuses_the_expired_cdc_waiver(capsys: pytest.CaptureFixture[str]) -> None:
    assert check_main(["--reference-date", "2027-03-02"]) == 1
    failures, _ = check(REPO_ROOT, MANIFEST_PATH, reference_date=date(2027, 3, 2))
    assert [(f.requirement, f.member) for f in failures] == [CDC_KEY], [f.describe() for f in failures]
    assert "waiver expired on 2027-03-01" in failures[0].problem
    assert "waiver expired on 2027-03-01" in capsys.readouterr().err


def test_the_cdc_waiver_is_the_recorded_ruling_over_its_kept_history() -> None:
    disposition = _member(_load_manifest(), *CDC_KEY)["disposition"]
    assert _cdc_waiver_violations(disposition, _cdc_prior_blocked_record()) == []
    prior = _cdc_prior_blocked_record()
    assert prior is not None and prior["state"] == "BLOCKED_BY_EVIDENCE"
    assert resolve(REPO_ROOT, _member(_load_manifest(), *CDC_KEY)["evidence"]) is None
    assert "#1340" in disposition["scope"]
    evidence = CDC_EVIDENCE_DOC.read_text(encoding="utf-8")
    assert CDC_DECISION_ANCHOR in evidence
    ruling = evidence.split(CDC_DECISION_ANCHOR, 1)[1]
    for fact in (
        "HUMAN-ODP-OPEN-REQUIREMENT-DISPOSITIONS-001",
        "2026-12-01T06:32:26Z",
        "蔡尚志",
        "`2027-03-01`",
        "不宣稱 live CDC 已驗證",
    ):
        assert fact in ruling, fact


@pytest.mark.parametrize("key", sorted(RECONCILED), ids=lambda k: f"{k[0]}::{k[1]}")
def test_each_reconciled_symbol_imports_and_resolves(key: tuple[str, str]) -> None:
    expected = RECONCILED[key]
    target: Any = importlib.import_module(expected["module"])
    for attr in expected["attrs"]:
        target = getattr(target, attr)
    assert callable(target) or isinstance(target, type) or target is not None
    assert resolve(REPO_ROOT, expected["evidence"]) is None


@pytest.mark.parametrize(
    "merge", sorted({e["merge"] for e in RECONCILED.values()}), ids=lambda sha: sha[:8]
)
def test_each_cited_merge_is_in_this_history(merge: str) -> None:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", merge, "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if result.returncode == 128:
        pytest.skip(
            f"git history unavailable for {merge}: {result.stderr.decode(errors='replace')}"
        )
    assert result.returncode == 0, f"{merge} is not an ancestor of HEAD"


def test_the_zip_member_is_the_recorded_sa06_bytes() -> None:
    data = _sa06_bytes()
    assert hashlib.sha256(data).hexdigest() == SA06_SHA256
    text = data.decode("utf-8")
    assert "doc_id: ODP-SA-06" in text
    assert "version: 0.1.0" in text
    # The status that keeps ratification open is in the bytes, not inferred.
    assert "status: draft-for-review" in text
    assert text.split("\n")[AVM001_LINE - 1].startswith(AVM001_ROW_PREFIX)


def test_the_strict_xfail_markers_on_the_depreciation_contract_are_gone() -> None:
    """The old disposition promised the markers would be removed by an implementation."""
    source = (
        REPO_ROOT / "modules" / "avm" / "tests" / "test_avm_depreciation_contract.py"
    ).read_text(encoding="utf-8")
    assert "@pytest.mark.xfail" not in source


def test_the_docs_mirror_the_corrected_states() -> None:
    governance = GOVERNANCE_DOC.read_text(encoding="utf-8")
    for heading, state in (
        ("#### 成員：`PREDICTION_DRIFT`", "BLOCKED_BY_EVIDENCE"),
        ("#### 成員：`EVENT`", "BLOCKED_BY_EVIDENCE"),
        ("#### 成員：`CDC`", "DECIDED"),
        ("#### 成員：`DEPRECIATION`", "BLOCKED_BY_EVIDENCE"),
    ):
        section = governance.split(heading, 1)[1].split("#### ", 1)[0]
        status_line = section.split("\n")[1]
        assert status_line.startswith(f"- **處置狀態**：`{state}`"), heading
        assert "`status: satisfied`" in status_line, heading

    cdc = governance.split("#### 成員：`CDC`", 1)[1].split("#### ", 1)[0]
    for value in CDC_WAIVER.values():
        assert f"`{value}`" in cdc, value
    # The superseded BLOCKED_BY_EVIDENCE record and the #1340 history stay readable.
    assert "    - **處置狀態**：`BLOCKED_BY_EVIDENCE`" in cdc
    assert "PR #1340" in cdc and "D20" in cdc and "H07" in cdc

    provenance = PROVENANCE_DOC.read_text(encoding="utf-8")
    assert SA06_SHA256 in provenance
    assert f"observed_ref: {HISTORICAL_OBSERVED_REF}" in provenance
    assert "## 2026-10-03 更正" in provenance
    # The 2026-09-03 record is kept, not rewritten.
    assert "### `ODP-SA-06`\n\n- **Status:** `BLOCKED_BY_EVIDENCE`" in provenance


# --------------------------------------------------------------------- negative


def test_reverting_adjust_to_the_answered_operational_gap_is_refused() -> None:
    manifest = _load_manifest()
    member = _member(manifest, "ODP-FR-INTV-006", "ADJUST")
    member["disposition"] = copy.deepcopy(member["disposition"]["history"][0])
    problems = reconciliation_violations(manifest)
    assert any("ADJUST regressed" in p for p in problems), problems


@pytest.mark.parametrize("approval_bytes", [None, b'{"decision":"approved"}\n'])
def test_adjust_without_the_actual_human_receipt_is_refused(approval_bytes: bytes | None) -> None:
    problems = _adjust_confirmation_violations(_load_manifest(), approval_bytes)
    assert any("confirmation bytes" in p for p in problems), problems


def test_adjust_with_a_fabricated_confirmation_reference_is_refused() -> None:
    manifest = _load_manifest()
    reference = _member(manifest, "ODP-FR-INTV-006", "ADJUST")["disposition"]["operational_confirmation_ref"]
    reference["sha256"] = "0" * 64
    problems = reconciliation_violations(manifest)
    assert any("pinned operational confirmation reference" in p for p in problems), problems


def test_adjust_cannot_skip_the_implementation_ready_transition() -> None:
    manifest = _load_manifest()
    disposition = _member(manifest, "ODP-FR-INTV-006", "ADJUST")["disposition"]
    disposition["history"].pop()
    disposition["previous_state"] = "BLOCKED_BY_EVIDENCE"
    problems = reconciliation_violations(manifest)
    assert any("lawful evidence-to-implementation transition" in p for p in problems), problems
    assert not validate_transition("BLOCKED_BY_EVIDENCE", "VERIFIED")


@pytest.mark.parametrize("key", sorted(RECONCILED), ids=lambda k: f"{k[0]}::{k[1]}")
def test_reverting_a_member_to_its_stale_absent_record_is_refused(key: tuple[str, str]) -> None:
    manifest = _load_manifest()
    member = _member(manifest, *key)
    stale = RECONCILED[key]["stale_state"]
    member["status"] = "absent"
    member.pop("evidence")
    member["disposition"] = {
        "state": stale,
        "assigned_to": "Owner",
        "target_phase": "Batch 4a",
        "rationale": "Scheduled for implementation.",
        "next_review_date": "2026-10-01",
    }

    problems = reconciliation_violations(manifest)
    where = f"{key[0]}::{key[1]}"
    assert any(p.startswith(where) and "merged" in p for p in problems), problems
    assert any(p.startswith(where) and "stale" in p for p in problems), problems


@pytest.mark.parametrize("key", sorted(RECONCILED), ids=lambda k: f"{k[0]}::{k[1]}")
def test_promoting_a_member_to_verified_without_a_live_receipt_is_refused(
    key: tuple[str, str],
) -> None:
    """The checker accepts satisfied+VERIFIED, so this module must be the one that refuses it."""
    manifest = _load_manifest()
    _member(manifest, *key)["disposition"] = {"state": "VERIFIED"}

    problems = reconciliation_violations(manifest)
    assert any(f"{key[0]}::{key[1]}" in p and "BLOCKED_BY_EVIDENCE" in p for p in problems), (
        problems
    )


def test_reverting_cdc_to_its_blocked_record_drops_the_waiver_and_is_refused() -> None:
    manifest = _load_manifest()
    member = _member(manifest, *CDC_KEY)
    prior = _cdc_prior_blocked_record()
    assert prior is not None
    member["disposition"] = copy.deepcopy(prior)
    problems = reconciliation_violations(manifest)
    assert any("lost its recorded 2026-12-01 DECIDED waiver" in p for p in problems), problems


@pytest.mark.parametrize(
    "field, value",
    [
        ("decider", "Claude2"),
        ("decider", "Human/Ops (Architecture Board)"),
        ("decision_date", "2026-11-30"),
        ("risk_owner", "Data Platform Lead"),
        ("expiry", "2027-09-01"),
        ("formal_decision_ref", "docs/governance/ODP_REQUIREMENT_DISPOSITIONS.md"),
    ],
)
def test_a_cdc_waiver_other_than_the_recorded_ruling_is_refused(field: str, value: str) -> None:
    manifest = _load_manifest()
    _member(manifest, *CDC_KEY)["disposition"][field] = value
    problems = reconciliation_violations(manifest)
    assert any(f"waiver {field} is {value!r}" in p for p in problems), problems


def test_a_cdc_waiver_that_drops_its_blocked_history_is_refused() -> None:
    manifest = _load_manifest()
    _member(manifest, *CDC_KEY)["disposition"]["history"].pop()
    problems = reconciliation_violations(manifest)
    assert any("does not follow its BLOCKED_BY_EVIDENCE history" in p for p in problems), problems


def test_a_cdc_waiver_that_rewrites_the_blocked_record_is_refused() -> None:
    manifest = _load_manifest()
    _member(manifest, *CDC_KEY)["disposition"]["history"][-1]["evidence_needed"] = "none"
    problems = reconciliation_violations(manifest)
    assert any("history lost its evidence_needed verbatim" in p for p in problems), problems


def test_a_cdc_waiver_that_drops_the_live_evidence_list_is_refused() -> None:
    manifest = _load_manifest()
    _member(manifest, *CDC_KEY)["disposition"].pop("evidence_needed")
    problems = reconciliation_violations(manifest)
    assert any("dropped the live evidence still required" in p for p in problems), problems
    assert any("CDC names no remaining live evidence" in p for p in problems), problems


def test_event_cannot_borrow_the_cdc_waiver() -> None:
    manifest = _load_manifest()
    event = _member(manifest, "ODP-FR-INT-001", "EVENT")["disposition"]
    cdc = _member(manifest, *CDC_KEY)["disposition"]
    event.update({k: cdc[k] for k in ("state", *WAIVER_SIGNAL_FIELDS, "reopen_trigger")})
    problems = reconciliation_violations(manifest)
    assert any(p.startswith("ODP-FR-INT-001::EVENT disposition is 'DECIDED'") for p in problems), problems
    assert any(p.startswith("ODP-FR-INT-001::EVENT carries decision fields") for p in problems), problems


@pytest.mark.parametrize("key", sorted(PRESERVED_GAPS), ids=lambda k: f"{k[0]}::{k[1]}")
def test_closing_a_preserved_human_or_live_gap_is_refused(key: tuple[str, str]) -> None:
    manifest = _load_manifest()
    member = _member(manifest, *key)
    member["status"] = "satisfied"
    member["disposition"] = {"state": "VERIFIED"}

    problems = reconciliation_violations(manifest)
    assert any(p.startswith(f"{key[0]}::{key[1]} gap changed") for p in problems), problems


def test_a_tampered_recorded_hash_is_refused() -> None:
    manifest = _load_manifest()
    manifest["_source_provenance"]["records"]["ODP-SA-06"]["source_artifact"]["content_sha256"] = (
        "0" * 64
    )

    problems = reconciliation_violations(manifest)
    assert any("content_sha256 does not match" in p for p in problems), problems


def test_tampered_source_bytes_are_refused() -> None:
    """A ref that yields a ZIP whose member was edited is refused at every hash."""
    tampered = _sa06_bytes().replace("正常化調整".encode(), "正常化".encode(), 1)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(SA06_MEMBER, tampered)

    def read_blob(ref: str, path: str) -> bytes | None:
        return buffer.getvalue() if (ref, path) == (SA06_LOCATED_REF, ZIP_PATH.name) else None

    problems = reconciliation_violations(_load_manifest(), read_blob)
    assert any("SA-06 bytes hash" in p for p in problems), problems
    assert any("container_git_blob does not match" in p for p in problems), problems
    assert any("container_sha256 does not match" in p for p in problems), problems
    assert any("row_text differs" in p for p in problems), problems


@pytest.mark.parametrize("record_id", ["ODP-SA-06", "ODP-FR-AVM-001"])
def test_a_location_at_a_nonexistent_ref_is_refused(record_id: str) -> None:
    manifest = _load_manifest()
    artifact = manifest["_source_provenance"]["records"][record_id]["source_artifact"]
    artifact["location"] = artifact["location"].replace(SA06_LOCATED_REF, NONEXISTENT_REF)
    artifact["located_ref"] = NONEXISTENT_REF

    problems = reconciliation_violations(manifest)
    assert any(
        p.startswith(record_id) and NONEXISTENT_REF in p and "does not resolve" in p
        for p in problems
    ), problems


@pytest.mark.parametrize("record_id", ["ODP-SA-06", "ODP-FR-AVM-001"])
def test_a_location_ref_other_than_the_located_ref_is_refused(record_id: str) -> None:
    """The location must read the ZIP at the very commit the record says it was found at."""
    manifest = _load_manifest()
    other = subprocess.run(
        ["git", "rev-parse", f"{SA06_LOCATED_REF}^1"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    artifact = manifest["_source_provenance"]["records"][record_id]["source_artifact"]
    artifact["location"] = artifact["location"].replace(SA06_LOCATED_REF, other)

    problems = reconciliation_violations(manifest)
    assert any(p.startswith(record_id) and "is not its located_ref" in p for p in problems), (
        problems
    )


def test_an_avm_row_located_at_a_different_ref_than_sa06_is_refused() -> None:
    manifest = _load_manifest()
    other = subprocess.run(
        ["git", "rev-parse", f"{SA06_LOCATED_REF}^1"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    artifact = manifest["_source_provenance"]["records"]["ODP-FR-AVM-001"]["source_artifact"]
    artifact["location"] = artifact["location"].replace(SA06_LOCATED_REF, other)
    artifact["located_ref"] = other

    problems = reconciliation_violations(manifest)
    assert any("different ref than its parent" in p for p in problems), problems


@pytest.mark.parametrize("record_id", ["ODP-SA-06", "ODP-FR-AVM-001"])
def test_a_location_naming_another_member_is_refused(record_id: str) -> None:
    manifest = _load_manifest()
    artifact = manifest["_source_provenance"]["records"][record_id]["source_artifact"]
    artifact["location"] = artifact["location"].replace(SA06_MEMBER, "ODP-SA-05_MISSING.md")

    problems = reconciliation_violations(manifest)
    assert any(p.startswith(record_id) and "is not the ZIP member" in p for p in problems), problems
    assert any(p.startswith(record_id) and "no readable" in p for p in problems), problems


def test_an_avm_location_off_its_row_is_refused() -> None:
    manifest = _load_manifest()
    artifact = manifest["_source_provenance"]["records"]["ODP-FR-AVM-001"]["source_artifact"]
    artifact["location"] = artifact["location"].replace(f"#L{AVM001_LINE}", "#L105")

    problems = reconciliation_violations(manifest)
    assert any(f"does not point at line {AVM001_LINE}" in p for p in problems), problems


def test_a_tampered_avm_row_hash_is_refused() -> None:
    manifest = _load_manifest()
    manifest["_source_provenance"]["records"]["ODP-FR-AVM-001"]["source_artifact"]["row_sha256"] = (
        "f" * 64
    )

    problems = reconciliation_violations(manifest)
    assert any("row_sha256" in p for p in problems), problems


def test_reverting_provenance_to_not_found_is_refused() -> None:
    manifest = _load_manifest()
    record = manifest["_source_provenance"]["records"]["ODP-SA-06"]
    old = copy.deepcopy(record["history"][0]["canonical_source"])
    record["canonical_source"] = old
    record.pop("source_artifact")

    problems = reconciliation_violations(manifest)
    assert any("still records the bytes as not found" in p for p in problems), problems
    assert any("blocked_reason still says" in p for p in problems), problems


def test_treating_found_bytes_as_ratified_is_refused() -> None:
    manifest = _load_manifest()
    record = manifest["_source_provenance"]["records"]["ODP-SA-06"]
    record["status"] = "VERIFIED"
    record["canonical_source"]["ratified"] = True

    problems = reconciliation_violations(manifest)
    assert any("ODP-SA-06 claims ratification" in p for p in problems), problems


def test_dropping_the_historical_observation_is_refused() -> None:
    manifest = _load_manifest()
    record = manifest["_source_provenance"]["records"]["ODP-FR-AVM-001"]
    record["history"] = [
        h for h in record["history"] if h.get("observed_ref") != HISTORICAL_OBSERVED_REF
    ]

    problems = reconciliation_violations(manifest)
    assert any("lost its 2026-09-03 observation" in p for p in problems), problems
