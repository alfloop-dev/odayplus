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

### Original attachments and provenance

When `ODP_SOURCE_SNAPSHOT_BUCKET` is configured with the existing GCS/object-store
owner (`SurveyGcsObjectStore` via `VerifiedAVMAttachmentContent`), the dealroom
supports generation-pinned original attachment upload, revocation, and download
bound to `fileId`, `version`, `sha256`, optional `expiresAt`, and revocation state:

- `POST /api/v1/operator/avm/cases/{case_id}/dataroom/attachments`
- `POST /api/v1/operator/avm/cases/{case_id}/dataroom/attachments/{file_id}/revoke`
- `GET /api/v1/operator/avm/cases/{case_id}/dataroom/attachments/{file_id}?version=<n>`

Without a configured object-store bucket, `attachmentProvider.available` stays
`false` (`AVM_SOURCE_DOCUMENT_BYTES_NOT_PROVIDED`) and attachment endpoints fail
closed with `503 AVM_ATTACHMENT_PROVIDER_UNAVAILABLE` rather than returning empty
files. No second object store backend, export queue, audit registry, or
calculation path is created here.

Data provenance (`businessData`, `externalData`) is classified strictly by the
shared fail-closed classifier (`modules/opsboard/audit/application/report_provenance.py`)
from explicit recorded metadata or canonical snapshot namespace prefixes
(`sim-unified-`/`simulated:` vs `live-observed:` vs `emgi:`/`external-observed:`).
Opaque snapshot IDs remain **unknown** (`AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED`),
never inferred from model execution mode.

Valuation assumptions (normalized margin, depreciation metadata, and sanitized
lens evidence) are exported directly from the retained snapshot. Cash-flow
schedules and sensitivity scenarios remain explicitly marked `unavailable` because
the underlying valuation contract does not record them. Same-version remote UAT
remains pending; this slice does not close the entire W29 card.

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
