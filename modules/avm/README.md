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

Data provenance (`businessData`, `externalData`) comes from the shared fail-closed
classifier (`modules/opsboard/audit/application/report_provenance.py`):

- `live_observed` / `external_observed` require provenance the server verified.
  The native AVM case records none and its `source_snapshot_ids` are typed by the
  case creator, so an AVM report currently never says observed. Ids that merely
  look observed (`live-observed:`, `external-observed:`, `emgi:`) stay **unknown**
  with `SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED`.
- Store Ops Forecast events arrive in the `POST /jobs` body, so their `REAL` word is a
  caller claim that no server source binding verifies. It never says observed: the
  data stays unknown (`SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED`), or `SIMULATED` when
  all its ids are simulated. The word itself is kept as `recordedDataProvenance`.
  No Forecast producer records verified provenance today, so none says observed.
- `SIMULATED` is also accepted from a `sim-`/`simulated:` id prefix, since
  that can only lower the claim (`classificationBasis: declared_simulated_namespace`).
  A verified observed record with any simulated id is unknown
  (`SOURCE_DATA_PROVENANCE_AMBIGUOUS`).
  Simulated ids mixed with other business ids are unknown
  (`SOURCE_DATA_PROVENANCE_AMBIGUOUS`).
- Other ids stay unknown (`AVM_SOURCE_DATA_PROVENANCE_NOT_RECORDED`); model
  execution mode is never used.

The case detail returns this result as `dataProvenance`; an export retains that same
value in its JSON (hence CSV/PDF) and lists it under `exports[].artifact.dataProvenance`,
which is what the DataRoom screen shows. Exports retained before this field list `null`.
The Forecast evidence read returns the same classifier's result as
`sourceClassification`, which the screen shows and its report carries as
`dataProvenance`. A Forecast download is pinned to the output id and version on
screen, not to the root-cause judgement: if root-cause evidence changes between the
read and the download, the report shows the newer judgement.

Attachment upload and revocation are API-only for now; the screen lists and downloads.
Neither same-version remote readback nor a real GCS attachment has been verified.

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
