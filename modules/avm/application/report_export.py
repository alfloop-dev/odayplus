"""Format an already authorized retained AVM snapshot, without recalculating it.

The dealroom reader owns source/audit/tenant admission. CSV uses the existing
formula-safe evidence writer; PDF uses the existing embedded-font renderer.
No artifacts, jobs, approvals or source documents are created here.
"""
from __future__ import annotations

import hashlib
import json

from modules.opsboard.audit.application.evidence_artifact import (
    EvidenceArtifact,
    EvidenceArtifactUnavailable,
    _csv_bytes,
)
from modules.opsboard.audit.application.evidence_general_formats import _pdf


def render_avm_report(content: bytes, format: str) -> EvidenceArtifact:
    if format not in {"json", "csv", "pdf"}:
        raise EvidenceArtifactUnavailable("unsupported AVM report format")
    if format == "json":
        return EvidenceArtifact(content, hashlib.sha256(content).hexdigest(), "application/json")
    try:
        document = json.loads(content)
    except (ValueError, UnicodeError) as exc:
        raise EvidenceArtifactUnavailable("invalid retained AVM snapshot") from exc
    if not isinstance(document, dict) or document.get("format") != "avm-dataroom-json-v1":
        raise EvidenceArtifactUnavailable("unsupported retained AVM snapshot")
    if format == "pdf":
        provenance = document.get("dataProvenance") if isinstance(document.get("dataProvenance"), dict) else {}
        business_prov = provenance.get("businessData", "unknown")
        external_prov = provenance.get("externalData", "unknown")
        basis = provenance.get("classificationBasis", "unrecorded")
        return _pdf("Recorded AVM valuation / DataRoom snapshot\n"
            "Not a complete source-document package. Missing data is not supplied.\n"
            f"Data provenance: business={business_prov}, external={external_prov} (basis={basis}).\n"
            "Observed provenance requires a producer record; snapshot id prefixes and model mode do not establish it.\n\n"
            + json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))

    rows = []

    def leaves(value, path):
        if isinstance(value, dict) and value:
            for key, item in sorted(value.items()):
                leaves(item, f"{path}.{key}" if path else key)
        elif isinstance(value, list) and value:
            for index, item in enumerate(value):
                leaves(item, f"{path}[{index}]")
        else:
            # JSON scalar encoding preserves null/boolean/empty collection
            # distinctions and exact numbers; no empty value is turned to zero.
            rows.append({"field": path, "value": json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)})

    leaves(document, "")
    data = _csv_bytes(rows)
    return EvidenceArtifact(data, hashlib.sha256(data).hexdigest(), "text/csv")
