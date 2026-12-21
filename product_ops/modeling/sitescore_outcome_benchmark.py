import argparse
import json
import math
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from models.sitescore import opening_outcome as _opening_outcome
from models.sitescore.opening_outcome import (
    build_discovery_inventory_sql,
    build_sitescore_gate2_receipt,
    build_sitescore_opening_outcome_model_card,
    evaluate_sitescore_opening_outcome_benchmark,
    normalize_candidate_site_inventory_row,
)

DEFAULT_EVIDENCE_DIR = Path(__file__).resolve().parents[2] / "docs" / "evidence" / "models"
DEFAULT_RECEIPT_PATH = DEFAULT_EVIDENCE_DIR / "sitescore_gate2_receipt.json"
DEFAULT_MODEL_CARD_PATH = DEFAULT_EVIDENCE_DIR / "sitescore_model_card.json"
DEFAULT_EVIDENCE_DOC_PATH = DEFAULT_EVIDENCE_DIR / "ODP-PLAN-SITESCORE-OUTCOME-001.md"


def run_benchmark_from_inventory(
    db_url: str | None = None,
    records: Sequence[dict[str, Any]] | None = None,
    prediction_receipt: dict[str, Any] | None = None,
    *,
    observed_at: str | datetime | None = None,
) -> Any:
    """Load inventory records or evaluate provided candidate site records."""
    if records is not None:
        provenance = "provided_records" if records else "no_source"
        return evaluate_sitescore_opening_outcome_benchmark(
            records,
            prediction_receipt=prediction_receipt,
            provenance=provenance,
            observed_at=observed_at,
        )

    effective_observed_at: str | datetime = (
        _opening_outcome.datetime.now(UTC) if observed_at is None else observed_at
    )

    # In PG16 environment if DB URL is provided
    if db_url and "postgresql" in db_url.lower():
        try:
            import psycopg
            with psycopg.connect(db_url) as conn, conn.cursor() as cur:
                cur.execute("SELECT to_regclass('model_ready.sitescore_predictions')")
                query = build_discovery_inventory_sql(has_predictions_table=cur.fetchone()[0] is not None)
                cur.execute(query)
                columns = [column.name for column in cur.description]
                fetched = [
                    normalize_candidate_site_inventory_row(dict(zip(columns, row, strict=True)))
                    for row in cur.fetchall()
                ]
                return evaluate_sitescore_opening_outcome_benchmark(
                    fetched,
                    prediction_receipt=prediction_receipt,
                    provenance="pg16_query",
                    observed_at=effective_observed_at,
                    discovery_inventory_query=query,
                )
        except Exception as exc:
            print(f"Notice: PostgreSQL inventory query failed ({exc}); failing closed.", file=sys.stderr)
            return evaluate_sitescore_opening_outcome_benchmark(
                [],
                provenance="unreachable_db",
                db_error=str(exc),
                observed_at=effective_observed_at,
            )

    # Default inventory check (no source provided)
    return evaluate_sitescore_opening_outcome_benchmark(
        [],
        provenance="no_source",
        observed_at=effective_observed_at,
    )


def write_evidence_markdown(
    receipt: dict[str, Any],
    output_path: Path,
) -> None:
    """Write human-readable markdown evidence document for Gate 2 receipt."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    status = receipt.get("gate_status", "UNKNOWN")
    summary = receipt.get("benchmark_summary", {})
    handback = receipt.get("handback", {})
    observed_at = receipt.get("observed_at", "")
    provenance = receipt.get("provenance", summary.get("provenance", "unknown"))
    integrity_sha = receipt.get("integrity", {}).get("content_sha256", "")

    labels_status = 'PASS' if summary.get('mature_label_count', 0) >= 200 else 'FAIL (GOVERNED_DISABLED)'
    pred_cov_status = 'PASS' if summary.get('prediction_coverage_ratio', 0.0) >= 0.70 else 'FAIL'
    bounds_cov_status = 'PASS' if summary.get('interval_bounds_coverage_ratio', 0.0) >= 0.70 else 'FAIL'
    m6_cov_status = 'PASS' if summary.get('m6_coverage_ratio', 0.0) >= 0.70 else 'FAIL'
    m12_cov_status = 'PASS' if summary.get('m12_coverage_ratio', 0.0) >= 0.70 else 'FAIL'
    p80_cov_status = 'PASS' if summary.get('p80_coverage', 0.0) >= 0.70 else 'FAIL'

    norm_mae = summary.get('normalized_mae', 999.0)
    mae_pass = summary.get('is_gate2_passed', False) or (
        summary.get('mature_label_count', 0) >= 200
        and summary.get('prediction_coverage_ratio', 0.0) >= 0.70
        and summary.get('interval_bounds_coverage_ratio', 0.0) >= 0.70
        and math.isfinite(norm_mae)
        and norm_mae <= summary.get('max_mae_threshold', 0.25)
    )
    mae_status = 'PASS' if mae_pass else 'FAIL (GOVERNED_DISABLED)'

    lines = [
        "# Gate 2 Receipt: SiteScore Opening Outcome Calibration Benchmark (ODP-PLAN-SITESCORE-OUTCOME-001)",
        "",
        "- **Task ID**: `ODP-PLAN-SITESCORE-OUTCOME-001`",
        f"- **Observed At**: `{observed_at}`",
        f"- **Gate Status**: `{status}`",
        f"- **Data Provenance**: `{provenance}`",
        f"- **Is Governed Disabled**: `{receipt.get('is_governed_disabled', False)}`",
        f"- **Integrity Content SHA256**: `{integrity_sha}`",
    ]
    if receipt.get("db_error"):
        lines.append(f"- **Database Error**: `{receipt['db_error']}`")

    lines.extend([
        "",
        "## Benchmark Inventory & Coverage Summary",
        "",
        "| Metric | Observed | Threshold / Required | Status |",
        "| --- | --- | --- | --- |",
        f"| Mature Labels | {summary.get('mature_label_count', 0)} | >= {summary.get('activation_threshold', 200)} | {labels_status} |",
        f"| Matched Predictions | {summary.get('matched_prediction_count', 0)} | N/A | INFO |",
        f"| Prediction Coverage | {summary.get('prediction_coverage_ratio', 0.0):.1%} | >= {summary.get('min_coverage_threshold', 0.70):.1%} | {pred_cov_status} |",
        f"| Interval Bounds Coverage | {summary.get('interval_bounds_coverage_ratio', 0.0):.1%} | >= {summary.get('min_coverage_threshold', 0.70):.1%} | {bounds_cov_status} |",
        f"| M6 Horizon Coverage | {summary.get('m6_coverage_ratio', 0.0):.1%} | >= {summary.get('min_coverage_threshold', 0.70):.1%} | {m6_cov_status} |",
        f"| M12 Horizon Coverage | {summary.get('m12_coverage_ratio', 0.0):.1%} | >= {summary.get('min_coverage_threshold', 0.70):.1%} | {m12_cov_status} |",
        f"| P80 Coverage Ratio | {summary.get('p80_coverage', 0.0):.1%} | >= {summary.get('min_coverage_threshold', 0.70):.1%} | {p80_cov_status} |",
        f"| Normalized MAE | {norm_mae:.3f} | <= {summary.get('max_mae_threshold', 0.25):.3f} | {mae_status} |",
        "",
        "## Handback & Governance Receipt",
        "",
        f"- **Handback Required**: `{handback.get('handback_required', False)}`",
        f"- **Reason Code**: `{handback.get('reason_code', '')}`",
    ])

    if handback.get("backfill_owner"):
        lines.append(f"- **Backfill Owner**: `{handback['backfill_owner']}`")
    if handback.get("backfill_task_id"):
        lines.append(f"- **Backfill Task ID**: `{handback['backfill_task_id']}`")
    if handback.get("prediction_source_task_id"):
        lines.append(f"- **Prediction Source Task ID**: `{handback['prediction_source_task_id']}`")
    if handback.get("discovery_inventory_query"):
        lines.append(f"- **Discovery Inventory Query**: `{handback['discovery_inventory_query']}`")
    if "backfill_receipt_required" in handback:
        lines.append(f"- **Backfill Receipt Required**: `{handback['backfill_receipt_required']}`")

    if handback.get("reasons"):
        lines.append("- **Audit Reasons**:")
        for r in handback["reasons"]:
            lines.append(f"  - {r}")

    if handback.get("handback_action"):
        lines.append(f"- **Handback Action**: {handback['handback_action']}")

    lines.extend([
        "",
        "## Verification",
        "```bash",
        "pytest -q tests -k \"sitescore or opening_outcome or model_ready\" && git diff --check",
        "```",
        "",
    ])

    output_path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run SiteScore opening outcome inventory coverage calibration benchmark & generate Gate 2 receipt."
    )
    parser.add_argument(
        "--inventory-version",
        default="candidate-site-view-v2",
        help="Model-ready inventory view version",
    )
    parser.add_argument(
        "--output-receipt",
        type=Path,
        default=DEFAULT_RECEIPT_PATH,
        help="Path for Gate 2 receipt JSON output",
    )
    parser.add_argument(
        "--output-model-card",
        type=Path,
        default=DEFAULT_MODEL_CARD_PATH,
        help="Path for Model Card JSON output",
    )
    parser.add_argument(
        "--output-evidence",
        type=Path,
        default=DEFAULT_EVIDENCE_DOC_PATH,
        help="Path for evidence Markdown output",
    )
    parser.add_argument(
        "--db-url",
        help="Optional PostgreSQL database URL",
    )

    parser.add_argument(
        "--observed-at",
        help="ISO observation timestamp for reproducible maturity evaluation (defaults to current UTC time)",
    )

    args = parser.parse_args(argv)

    db_url = args.db_url or os.getenv("ODAY_DATABASE_URL") or os.getenv("ODP_DATABASE_URL")
    benchmark_result = run_benchmark_from_inventory(db_url=db_url, observed_at=args.observed_at)

    model_card = build_sitescore_opening_outcome_model_card(
        benchmark_result,
        version=args.inventory_version,
    )
    model_card_dict = model_card.to_dict()
    from models.sitescore.opening_outcome import compute_model_card_sha256
    model_card_hash = compute_model_card_sha256(model_card_dict)

    receipt = build_sitescore_gate2_receipt(
        benchmark_result,
        inventory_version=args.inventory_version,
        model_card=model_card,
        model_card_hash=model_card_hash,
    )

    args.output_receipt.parent.mkdir(parents=True, exist_ok=True)
    args.output_receipt.write_text(
        json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    args.output_model_card.parent.mkdir(parents=True, exist_ok=True)
    args.output_model_card.write_text(
        json.dumps(model_card.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )

    write_evidence_markdown(receipt, args.output_evidence)

    print(f"Generated Gate 2 Receipt: {args.output_receipt}")
    print(f"Generated Model Card: {args.output_model_card}")
    print(f"Generated Evidence Doc: {args.output_evidence}")
    print(f"Status: {receipt['gate_status']} (Reason: {receipt['handback']['reason_code']})")

    return 0


if __name__ == "__main__":
    sys.exit(main())
