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
    fetched_rows: list[dict[str, Any]] | None = None,
) -> Any:
    """Load inventory records or evaluate provided candidate site records.

    ``fetched_rows`` receives the evaluated database rows so the caller can verify a receipt against them.
    """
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
                result = evaluate_sitescore_opening_outcome_benchmark(
                    fetched,
                    prediction_receipt=prediction_receipt,
                    provenance="pg16_query",
                    observed_at=effective_observed_at,
                    discovery_inventory_query=query,
                )
            # Do not publish rows until BOTH context managers have exited successfully. If
            # cleanup fails, the final result is unreachable_db and has no fetched manifest.
            if fetched_rows is not None:
                fetched_rows.extend(fetched)
            return result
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
    model_card: Any = None,
    dataset_manifest: Sequence[dict[str, Any]] | None = None,
) -> None:
    """Write human-readable markdown evidence document for Gate 2 receipt."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    report = evaluate_sitescore_gate2_receipt_for_report(
        receipt, model_card_artifact=model_card, dataset_manifest=dataset_manifest,
    )

    def _section(parent: Any, key: str) -> dict[str, Any]:
        value = parent.get(key) if isinstance(parent, dict) else None
        return value if isinstance(value, dict) else {}

    # A rejected receipt may hold anything here; it must still produce a report.
    receipt = receipt if isinstance(receipt, dict) else {}
    summary = _section(receipt, "benchmark_summary")
    handback = _section(receipt, "handback")

    lines = [
        "# Gate 2 Receipt: SiteScore Opening Outcome Calibration Benchmark (ODP-PLAN-SITESCORE-OUTCOME-001)",
        "",
        "- **Task ID**: `ODP-PLAN-SITESCORE-OUTCOME-001`",
        f"- **Observed At**: `{receipt.get('observed_at', '')}`",
        f"- **Gate Status**: `{report.gate_status}`",
    ]
    if report.declared_gate_status != report.gate_status:
        lines.append(f"- **Declared Gate Status (Rejected)**: `{report.declared_gate_status}`")
    lines.extend([
        f"- **Data Provenance**: `{receipt.get('provenance', summary.get('provenance', 'unknown'))}`",
        f"- **Is Governed Disabled**: `{not report.is_gate2_passed}`",
        f"- **Integrity Content SHA256**: `{_section(receipt, 'integrity').get('content_sha256', '')}`",
    ])
    if report.errors:
        lines.append("- **Evidence Verification**: `UNTRUSTED`")
        lines.append("- **Evidence Verification Errors**:")
        lines.extend(f"  - {error}" for error in report.errors)
    if report.unconfirmed:
        lines.append("- **Not Confirmed (artifact not supplied to this report)**:")
        lines.extend(f"  - {note}" for note in report.unconfirmed)
    if receipt.get("db_error"):
        lines.append(f"- **Database Error**: `{receipt['db_error']}`")

    min_coverage = f">= {MIN_COVERAGE_THRESHOLD:.1%}"
    max_mae = f"<= {MAX_MAE_THRESHOLD:.3f}"
    lines.extend([
        "",
        "## Benchmark Inventory & Coverage Summary",
        "",
        "| Metric | Observed | Threshold / Required | Status |",
        "| --- | --- | --- | --- |",
    ])
    for label, required, name in (
        ("Mature Labels", f">= {ACTIVATION_THRESHOLD}", "mature_label_count"),
        ("Matched Predictions", "N/A", "matched_prediction_count"),
        ("Prediction Coverage (90d)", min_coverage, "prediction_coverage_ratio"),
        ("M6 Prediction Coverage", min_coverage, "m6_prediction_coverage_ratio"),
        ("M12 Prediction Coverage", min_coverage, "m12_prediction_coverage_ratio"),
        ("Interval Bounds Coverage", min_coverage, "interval_bounds_coverage_ratio"),
        ("M6 Horizon Coverage", min_coverage, "m6_coverage_ratio"),
        ("M12 Horizon Coverage", min_coverage, "m12_coverage_ratio"),
        ("P80 Coverage Ratio", min_coverage, "p80_coverage"),
        ("Normalized MAE (90d)", max_mae, "normalized_mae"),
        ("M6 Normalized MAE", max_mae, "m6_normalized_mae"),
        ("M12 Normalized MAE", max_mae, "m12_normalized_mae"),
        ("Normalized MAE Summary", f"all horizons {max_mae}", "mae_summary"),
    ):
        item = report.items[name]
        lines.append(f"| {label} | {item.observed} | {required} | {item.status} |")
    lines.extend([
        "",
        "This report restates the receipt's Gate 2 evidence. It does not approve or activate a model.",
        "",
        "## Handback & Governance Receipt",
        "",
        f"- **Handback Required**: `{not report.is_gate2_passed}`",
        f"- **Reason Code**: `{report.reason_code}`",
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

    if isinstance(handback.get("reasons"), (list, tuple)) and handback["reasons"]:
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
    inventory_rows: list[dict[str, Any]] = []
    benchmark_result = run_benchmark_from_inventory(
        db_url=db_url, observed_at=args.observed_at, fetched_rows=inventory_rows,
    )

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

    write_evidence_markdown(
        receipt,
        args.output_evidence,
        model_card=model_card_dict,
        dataset_manifest=inventory_rows or None,
    )

    print(f"Generated Gate 2 Receipt: {args.output_receipt}")
    print(f"Generated Model Card: {args.output_model_card}")
    print(f"Generated Evidence Doc: {args.output_evidence}")
    print(f"Status: {receipt['gate_status']} (Reason: {receipt['handback']['reason_code']})")

    return 0


if __name__ == "__main__":
    sys.exit(main())
