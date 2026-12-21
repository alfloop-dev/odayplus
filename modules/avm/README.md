# DealRoom AVM Module

## Retained report formats (W29 partial slice)

The existing operator DataRoom export command retains one masked JSON snapshot.
`GET /api/v1/operator/avm/cases/{case_id}/dataroom/exports/{export_id}?format=json|csv|pdf`
reads that exact snapshot after the original tenant/store/role, creator,
finance, report provenance and audit-integrity checks. JSON remains the default.
A newer valuation does not replace an earlier export's report/version.

- CSV is a field/value table (JSON scalar values, including explicit null and
  empty collections); it reuses the existing formula-safe evidence CSV writer.
- PDF reuses the existing embedded-font, paginated evidence renderer. It is a
  recorded snapshot, **not** a newly calculated valuation or a complete report.
- `X-Content-SHA256` identifies the downloaded representation. The strong
  `ETag` is `"<representation-sha256>:<canonical-json-sha256>"`, binding both
  the selected bytes and original retained JSON. Both headers already pass
  through the authenticated Web BFF; the browser checks both bindings.
  The direct API's `X-AVM-Download-Audit-Id` references the same owner's
  transactional download audit, binding both hashes and the original export
  audit. A generated response is not an external archive acknowledgement or
  proof of client receipt.
- Unsupported formats are rejected. Missing renderer dependencies/fonts or
  unsupported glyphs remain unavailable, not empty successful downloads.

### Explicit limits

DataRoom checklist readiness is reference coverage, not source-file availability.
Raw attachments remain unavailable: the current document contract has no
verified file ID/version or expiry/revocation binding. This change creates no
file storage, export queue, audit registry or calculation path.

The retained source does not record SIMULATED versus external-observed
provenance, so both remain **unknown**, not inferred from model execution mode.
Cash-flow schedules and sensitivity scenarios are not supplied. Forecast,
complete SiteScore/valuation reports, original attachments and same-version
remote acceptance remain W29 work; this slice does not close the whole card.

### Focused verification

`uv run --frozen --no-sync pytest -q modules/avm/tests/test_report_export.py tests/integration/test_operator_avm_dealroom.py`
checks real HTTP bytes, cross-format values, hashes/audit, reopened SQLite owner,
historical version preservation, current access revocation, exact formal-report
admission and unavailable-renderer/audit-failure behavior. This is synthetic
engineering/SQLite evidence, not production-model or remote UAT evidence.

Browser checks: `npm run typecheck --workspace=@oday-plus/web` and
`npm run test --workspace=@oday-plus/web -- features/operator/avm/reportExport.test.ts features/operator/__tests__/AVMDealRoomWorkspace.test.tsx`.
The helper environment initially lacks `tsc` and `vitest` (exit 127); these checks
must pass in a dependency-provisioned environment before review acceptance.
