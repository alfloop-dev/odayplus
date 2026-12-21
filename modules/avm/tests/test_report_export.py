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
