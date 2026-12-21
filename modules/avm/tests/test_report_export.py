"""Formats consume only the existing retained projection; no valuation execution."""
import csv
import hashlib
import io
import json

import pytest
from pypdf import PdfReader

from modules.avm.application.report_export import render_avm_report
from modules.opsboard.audit.application.evidence_artifact import EvidenceArtifactUnavailable


def test_formats_keep_exact_values_nulls_unicode_and_limits_without_recalculation():
    document = {"format": "avm-dataroom-json-v1", "report": {"fair_price": {"p10": 12.5, "p50": 25, "p90": 37.5},
        "reserve_price": None, "finance_approval": None, "lenses": [], "model_version": "估值版本"},
        "sourceDocumentBytesIncluded": False, "dataProvenance": {"businessData": "unknown", "externalData": "unknown"}}
    original = json.dumps(document, ensure_ascii=False).encode()
    artifacts = {format: render_avm_report(original, format) for format in ("json", "csv", "pdf")}
    assert artifacts["json"].content == original
    values = {row["field"]: json.loads(row["value"]) for row in csv.DictReader(io.StringIO(artifacts["csv"].content.decode()))}
    assert values["report.fair_price.p50"] == 25
    assert values["report.reserve_price"] is None
    assert values["report.lenses"] == []
    assert values["report.model_version"] == "估值版本"
    assert values["sourceDocumentBytesIncluded"] is False
    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(artifacts["pdf"].content)).pages)
    assert "估值版本" in text and '"p50": 25' in text
    assert "Not a complete source-document package" in text
    for format, artifact in artifacts.items():
        assert artifact.sha256 == hashlib.sha256(artifact.content).hexdigest()
        assert artifact == render_avm_report(original, format)


@pytest.mark.parametrize("format", ["csv", "pdf"])
def test_format_rejects_non_snapshot_content(format):
    with pytest.raises(EvidenceArtifactUnavailable):
        render_avm_report(b'{}', format)


def test_unknown_format_is_not_an_empty_artifact():
    with pytest.raises(EvidenceArtifactUnavailable):
        render_avm_report(b'{}', "html")


def test_shared_report_provenance_classifier_rules():
    from modules.opsboard.audit.application.report_provenance import classify_report_provenance

    sim = classify_report_provenance(
        source_snapshot_ids=["sim-unified-v1:store-1", "emgi:moi-rental:2026q1"],
        unrecorded_reason_code="AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED",
    )
    assert sim["businessData"] == "SIMULATED"
    assert sim["externalData"] == "external_observed"
    assert sim["classificationBasis"] == "canonical_snapshot_namespace"
    assert sim["reasonCode"] is None

    opaque = classify_report_provenance(
        source_snapshot_ids=["snap-opaque-1"],
        unrecorded_reason_code="AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED",
    )
    assert opaque["businessData"] == "unknown"
    assert opaque["externalData"] == "unknown"
    assert opaque["classificationBasis"] == "unrecorded"
    assert opaque["reasonCode"] == "AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED"

    mixed = classify_report_provenance(
        source_snapshot_ids=["simulated:pos-1", "live-observed:pos-2"],
        unrecorded_reason_code="AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED",
    )
    assert mixed["businessData"] == "unknown"
    assert mixed["reasonCode"] == "SOURCE_DATA_PROVENANCE_AMBIGUOUS"

    partial = classify_report_provenance(
        source_snapshot_ids=["simulated:pos-1"],
        unrecorded_reason_code="FORECAST_SOURCE_DATA_PROVENANCE_NOT_RECORDED",
    )
    assert partial["businessData"] == "SIMULATED"
    assert partial["externalData"] == "unknown"
    assert partial["reasonCode"] == "FORECAST_SOURCE_DATA_PROVENANCE_NOT_RECORDED_PARTIAL"


def test_enriched_avm_report_formats_preserve_assumptions_provenance_and_unavailable_sections():
    document = {
        "format": "avm-dataroom-json-v1",
        "report": {"fair_price": {"p10": 100.0, "p50": 150.0, "p90": 200.0}, "valuation_version": 2},
        "dataProvenance": {
            "businessData": "SIMULATED",
            "externalData": "external_observed",
            "classificationBasis": "canonical_snapshot_namespace",
            "reasonCode": None,
            "sourceSnapshotIds": ["sim-unified-v1:1", "emgi:tdx:1"],
        },
        "valuationAssumptions": {
            "normalizedMargin": {"normalized_gm": 55.0},
            "depreciationVersion": "avm-depreciation-not-applicable-v1",
            "depreciationApplied": False,
            "lensAssumptions": [],
        },
        "cashFlowSchedule": {"status": "unavailable", "reasonCode": "AVM_CASH_FLOW_SCHEDULE_NOT_RECORDED", "periods": []},
        "sensitivityAnalysis": {"status": "unavailable", "reasonCode": "AVM_SENSITIVITY_SCENARIOS_NOT_RECORDED", "scenarios": []},
        "attachments": [],
        "sourceDocumentBytesIncluded": False,
    }
    raw = json.dumps(document, ensure_ascii=False).encode()
    csv_artifact = render_avm_report(raw, "csv")
    pdf_artifact = render_avm_report(raw, "pdf")
    values = {row["field"]: json.loads(row["value"]) for row in csv.DictReader(io.StringIO(csv_artifact.content.decode()))}
    assert values["dataProvenance.businessData"] == "SIMULATED"
    assert values["dataProvenance.externalData"] == "external_observed"
    assert values["valuationAssumptions.normalizedMargin.normalized_gm"] == 55.0
    assert values["cashFlowSchedule.status"] == "unavailable"
    assert values["sensitivityAnalysis.status"] == "unavailable"
    pdf_text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf_artifact.content)).pages)
    assert "business=SIMULATED, external=external_observed" in pdf_text
    assert "AVM_CASH_FLOW_SCHEDULE_NOT_RECORDED" in pdf_text
    assert "AVM_SENSITIVITY_SCENARIOS_NOT_RECORDED" in pdf_text
