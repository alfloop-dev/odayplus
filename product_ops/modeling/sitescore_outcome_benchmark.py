import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from models.sitescore import opening_outcome as _opening_outcome
from models.sitescore.opening_outcome import (
    ACTIVATION_THRESHOLD,
    MAX_MAE_THRESHOLD,
    MIN_COVERAGE_THRESHOLD,
    build_discovery_inventory_sql,
    build_sitescore_gate2_receipt,
    build_sitescore_opening_outcome_model_card,
    evaluate_sitescore_gate2_receipt_for_report,
    evaluate_sitescore_opening_outcome_benchmark,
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
                fetched = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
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
    *,
    dataset_manifest: Sequence[dict[str, Any]] | None = None,
) -> None:
    """Write human-readable markdown evidence document for Gate 2 receipt."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    summary = receipt.get("benchmark_summary", {}) if isinstance(receipt, dict) else {}
    handback = receipt.get("handback", {}) if isinstance(receipt, dict) else {}
    observed_at = receipt.get("observed_at", "") if isinstance(receipt, dict) else ""
    provenance = (
        receipt.get("provenance", summary.get("provenance", "unknown"))
        if isinstance(receipt, dict) and isinstance(summary, dict)
        else "unknown"
    )
    integrity_sha = (
        receipt.get("integrity", {}).get("content_sha256", "")
        if isinstance(receipt, dict) and isinstance(receipt.get("integrity"), dict)
        else ""
    )

    report_eval = evaluate_sitescore_gate2_receipt_for_report(
        receipt,
        dataset_manifest=dataset_manifest,
    )

    lines = [
        "# Gate 2 Receipt: SiteScore Opening Outcome Calibration Benchmark (ODP-PLAN-SITESCORE-OUTCOME-001)",
        "",
        "- **Task ID**: `ODP-PLAN-SITESCORE-OUTCOME-001`",
        f"- **Observed At**: `{observed_at}`",
        f"- **Gate Status**: `{report_eval.effective_gate_status}`",
    ]
    if report_eval.declared_gate_status != report_eval.effective_gate_status:
        lines.append(f"- **Declared Gate Status (Rejected)**: `{report_eval.declared_gate_status}`")
    lines.extend([
        f"- **Data Provenance**: `{provenance}`",
        f"- **Is Governed Disabled**: `{report_eval.effective_is_governed_disabled}`",
        f"- **Integrity Content SHA256**: `{integrity_sha}`",
    ])
    if not report_eval.is_evidence_trusted:
        lines.append("- **Evidence Verification**: `UNTRUSTED`")
        if report_eval.trust_errors:
            lines.append("- **Evidence Verification Errors**:")
            for err in report_eval.trust_errors:
                lines.append(f"  - {err}")
    if isinstance(receipt, dict) and receipt.get("db_error"):
        lines.append(f"- **Database Error**: `{receipt['db_error']}`")

    lines.extend([
        "",
        "## Benchmark Inventory & Coverage Summary",
        "",
        "| Metric | Observed | Threshold / Required | Status |",
        "| --- | --- | --- | --- |",
        f"| Mature Labels | {report_eval.mature_labels.observed} | >= {ACTIVATION_THRESHOLD} | {report_eval.mature_labels.status} |",
        f"| Matched Predictions | {report_eval.matched_predictions.observed} | N/A | {report_eval.matched_predictions.status} |",
        f"| Prediction Coverage (90d) | {report_eval.prediction_coverage_90d.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.prediction_coverage_90d.status} |",
        f"| M6 Prediction Coverage | {report_eval.m6_prediction_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.m6_prediction_coverage.status} |",
        f"| M12 Prediction Coverage | {report_eval.m12_prediction_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.m12_prediction_coverage.status} |",
        f"| Interval Bounds Coverage | {report_eval.interval_bounds_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.interval_bounds_coverage.status} |",
        f"| M6 Horizon Coverage | {report_eval.m6_horizon_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.m6_horizon_coverage.status} |",
        f"| M12 Horizon Coverage | {report_eval.m12_horizon_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.m12_horizon_coverage.status} |",
        f"| P80 Coverage Ratio | {report_eval.p80_coverage.observed} | >= {MIN_COVERAGE_THRESHOLD:.1%} | {report_eval.p80_coverage.status} |",
        f"| Normalized MAE (90d) | {report_eval.normalized_mae_90d.observed} | <= {MAX_MAE_THRESHOLD:.3f} | {report_eval.normalized_mae_90d.status} |",
        f"| M6 Normalized MAE | {report_eval.m6_normalized_mae.observed} | <= {MAX_MAE_THRESHOLD:.3f} | {report_eval.m6_normalized_mae.status} |",
        f"| M12 Normalized MAE | {report_eval.m12_normalized_mae.observed} | <= {MAX_MAE_THRESHOLD:.3f} | {report_eval.m12_normalized_mae.status} |",
        f"| Normalized MAE Summary | {report_eval.normalized_mae_summary.observed} | all horizons <= {MAX_MAE_THRESHOLD:.3f} | {report_eval.normalized_mae_summary.status} |",
        "",
        "## Handback & Governance Receipt",
        "",
        f"- **Handback Required**: `{report_eval.effective_handback_required}`",
        f"- **Reason Code**: `{report_eval.effective_reason_code}`",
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
