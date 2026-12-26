---
doc_id: ODP-SD-INTAKE-MIGRATION-001
title: ODay Plus Assisted Listing Intake Migration, Reconciliation, and Rollout Runbook
version: 1.0.0
status: proposed
owner: Data Platform / Expansion Engineering / Platform SRE
reviewers: System Design / Product / Security / QA / Release Authority
updated_at: 2026-07-17
---

# ODay Plus Assisted Listing Intake Migration, Reconciliation, and Rollout Runbook

Normative for `SDI-023` and `SDI-024`. This runbook migrates the `dev` implementation—where listing ingestion may directly create `CandidateSiteDraft` and uses memory/SQLite adapters—to the explicit Intake, Listing, Identity, Decision, Assignment, Promotion, Cloud SQL/GCS/Cloud Tasks/Pub/Sub contracts.

### Current implementation ownership

Read the actual entry point and its callers before changing this flow. The
following owners are maintained; the migration phases below govern their cutover.

| Responsibility | Existing owner and integration point |
|---|---|
| Operator URL/manual intake and decisions | `modules/opsboard/application/network_listings.py`, called by the existing operator API and UI |
| Operator field completeness and matching | `modules/external_data/application/assisted_intake.py`; both the operator owner and `apps/worker/assisted_listing_intake/worker.py` use these shared rules |
| Native Intake and parser | `apps/api/app/routes/canonical_intakes.py`, the `canonical_intake_*` factories in `shared/infrastructure/persistence/factory.py`, and the registered `oday_worker` handlers |
| Listing/Candidate presentation metadata | The existing `NetworkListingService` metadata wrappers read and preserve current sidecars under the original repository guards. Listing and Candidate guards share one implementation while retaining their original physical collection/id lock keys. Candidate writes own seven projected fields, including explicit `None`; Only the original manual-new and explicit fixture-creation callers initialize tenant/heat-zone context; ordinary Listing presentation/status writes never restore removed scope keys or replace recorded scope, including an explicit unknown. Missing keys do not prove new-resource creation. Unprojected source scope/custody remains intact. Full replacement and independent review CAS remain repository contracts; this does not import custody, infer a business version or make separate resource/metadata writes one atomic unit. |
| Canonical match case persistence | `CanonicalMatchCaseRepository` in `shared/infrastructure/persistence/identity_cases_sql.py` |
| Canonical confirmation UI | Existing `CanonicalIntakeCasePicker` opens `CanonicalIdentityDecisionPanel`; `canonicalIntakeReadClient.ts` uses the account-bound Console transport for the existing planning, confirmation, decision and review APIs |
| Exact service approval and current evidence | `NativeIntakeIdentityOwner` reuses the case owner's parser/corpus evaluation and its existing identity graph proof; `CanonicalIdentityDecisionRepository` records the approved service decision |
| Approved identity execution | `IdentityExecutionService` and `CanonicalIdentityGraphRepository`; reuse their existing authority, version, job, audit and transaction boundaries |
| Service authentication | `ServiceIdentityVerifier` in `modules/opsboard/auth/service_identity.py`, through the existing `AuthenticationBoundary`; a signed job token alone grants no source use or business approval |
| Native target authorization projection | `native_intake_authorization_resource` in `modules/listing/application/intake_authorization.py`; the native Intake, case and identity-decision routers share target IDs and the existing Intake discriminator. Listing region comes from its actual effective Property; CandidateSite region comes from its explicitly bound Property, without reassignment. Other axes never come from the Intake. Each target retains its independent authorization check. |
| Native handoff and recovery | Existing `ODayScheduler.run_once` calls parser admission, `CanonicalMatchCaseRepository.match_partition` (also used by the parser CLI), and `NativeIntakeIdentityOwner.confirm_exact_partition`; canonical states and receipts retain progress |
| Scoped rollout policy and administration | `FeatureFlag` in `shared/auth/feature_flags.py` holds exact tenant or tenant/source units; `DurableFeatureFlagRegistry` retains one global CAS/audit owner. The existing admin routes register, configure scope, approve and enable that same record. Scope changes and explicit disable invalidate prior confirmation versions; they never reuse old approvals. Inside an existing same-engine business transaction, `is_enabled` protects the policy read through that transaction's commit or rollback. Outside that boundary it remains a preflight read; it cannot make a later external saga atomic. |
| Release governance configuration | `modules/listing/application/intake_release_governance.py` is the shared owner of the existing governed YAML loader and release-authority/live-evidence checks, moved from the release-only config module. Runtime activation and the existing release harness use this same implementation; neither writes approvals. |
| Legacy write refusal | `NetworkListingService._refuse_cut_over_write` is the only check; the V1 commands in `listings.py`, and batch submission, retry and execution through `refuse_cut_over_batch_intake` in `handlers.py`, call it through `refuse_cut_over_intake`. It reads `assisted_intake_v1_write` from the existing same-engine flag owner and refuses while the flag is **active**, the opposite of `require_operation_feature_flag`. Section 4 Phase 5 lists which writers are wired; the cutover is not complete. |
| Native target reads | The canonical Intake detail, processing-history and processing-evidence GETs bind the same-engine flag owner/queue and pass `assisted_intake_v1_read` into the existing `authorize_intake_action` decision. Verified tenant eligibility is additional to current role/ownership/field scope. Missing/corrupt owner is unavailable; missing enrollment is disabled. This read flag does not select a writer or gate submission. |

The native parser can reach `MATCHING`. The canonical case and decision API now
support human NEW/REVISION proposals and manager confirmation of the exact
parser/field/resource versions. The existing signed `identity-execution` job
owns CREATE/REVISE persistence, approved field application and the final READY
transition in the same fenced SQL/audit/outbox transaction. Current SQL human
and manual-source authority are rechecked at positive execution boundaries;
MERGE/SPLIT retain independent review. Routine confirmation does not fabricate a
second reviewer. A DATA_STEWARD additionally needs a governed data-quality case;
ordinary NEW/REVISION currently requires a manager.

The existing case owner now accepts authenticated service matching commands and
uses the shared matcher to record proposals. The existing parser CLI exposes
this through `--match-completed --matching-policy-version-id VERSION`. Actual
service proposals, human NEW/REVISION confirmation and the registered executor
have engineering SQL coverage. Exact cases can be approved and admitted with
`native_intake_identity --match-cases --tenant-id UUID --source-id SOURCE
--matching-policy-version-id VERSION`. This uses the existing authenticated
identity service, decision owner, durable receipt and signed `identity-execution`
job. The registered executor resolves the Intake to the existing Listing without
changing Listings, Properties, revisions, edges or human field proposals.
Automatic handoff is opt-in through `matching_policy_version_id` on each source
in the existing `ODP_NATIVE_INTAKE_PARSER_DEPLOYMENTS_JSON` binding. The scheduler
must have the same approved local parser archives and existing service
credentials as the workers. A reference never grants source use or approves a
policy: the existing owners recheck actual current SQL authority at every
positive boundary. Each tick admits at most 25 parsers, matching proposals and
exact confirmations per configured source. Human NEW/REVISION/POSSIBLE_MATCH
continues through the existing confirmation API. Independent phases retain
durable receipts; a later failure returns an unsuccessful scheduler receipt
with class-only errors and partial progress, never rewrites a successful parser.
Idle native ticks also report their actual scan result. No second queue,
checkpoint table, service registry or execution path is introduced.

The same opt-in tick now also calls the existing tenant owners for native
submission starts, identity checks, source-policy rechecks and checks,
retrieval admission, and human assisted-entry admission. Each consumes its
actual existing event/request and retains its own explicit startup policy,
current authority and bounded transaction. All corresponding runtime settings
must be configured; a missing setting fails its phase rather than creating a
capability or silently declaring completion. These tenant phases run once per
tick, before source-bound parser/matching/exact phases. Existing partition
progress and conflicts are retained in the same receipt.

The original `CanonicalNativeParserRunRepository.get` bounds each of its four
JSONB output cells to the fixed provider's existing 1,048,576-byte document
limit, measured as PostgreSQL `::text` UTF-8 bytes before returning the cell.
An oversized existing run raises the original typed conflict; it is never
reported as absent or as an empty-output run. The same tenant-scoped SELECT
retains the requested `FOR UPDATE` lock, original JSONB types and null values.
Identity planning uses this owner for its locked run read as well. The bound
covers those four SQL result cells, rather than Python memory usage or every
job/audit/parent row loaded by the complete history proof. Each caller retains
its original history proof, current-action source/account authority, field
masking and confirmation/execution checks. Historical proof grants no current
action authority and does not require reactivating retired settings.
Lifecycle-only metadata projections still omit all payloads.

Explicit native historical acquisitions now share `PostgresEngine.native_query`.
Each existing owner declares its necessary typed projection and logical row
groups. PostgreSQL measures each group's `row_to_json` UTF-8 text before the
driver receives data: the engineering limits are 4 MiB per logical group and
32 MiB cumulatively on the same actual root transaction. A multirow query
counts every selected row; one oversized group or a batch exceeding the
remaining allowance suppresses every data cell and raises a typed refusal.
It never becomes a missing row or a truncated successful batch. SQL NULL,
column types, original predicates, requested locks and explicit ordering remain
part of each owner's contract. These are projection limits, not a bound on
all database traffic, PostgreSQL/Python memory or compressed storage.

The existing native command budgets activate the counter. Nested budgets and
transactions adopt it; savepoint rollback does not refund acquired bytes, and
zero remaining bytes cannot fall through to an ordinary queue read. The
original `DurableJobQueue.get` participates once that root is active. The
engine reserves before the original query/normalization seam; a transport
failure retains the reservation. A validated response settles actual bytes
before the original graph or queue decoder runs, so a subsequent decode or
proof failure retains that acquisition's charge. No fact or successful proof
is cached on the root. Existing deadlines, tenant checks, authority, versions,
fences and final positive rechecks continue independently.

`CanonicalIdentityGraphRepository.native_one` delegates to its original `_one`
with explicit projection arguments. Owned read adapters must forward those
arguments or refuse; an incompatible adapter is never retried as an unbounded
read. The parser's required job read and manual parent's optional raw job read
retain their different original decoding boundaries. Physical, event, audit,
transition and pending-command batch reads use these same acquisition owners.
The independently executed graph-continuation proof starts byte accounting
before its historical event/decision/job/audit/queue reads; the later parser
budget adopts that counter without moving or resetting either time contract.
The canonical audit getter retains its full immutable hash and original codec.

This integration does not qualify every early generic Intake/case read, current
grant query, positive audit write or database operation as bounded. Whole
current-head checks, remaining acquisition review, migration/canary gates and
human acceptance remain separate rollout requirements.

The unpublished local integration connects the nine identified historical reads:
the identity and source-policy admission audit fallbacks (one each),
retrieval `_parent` (three), normal recheck `_source_producer` (three), and the
parser cancellation lost-commit-response resolver (one). Real PostgreSQL controls
now cover the two original audit counterexamples, five other large necessary
cells, and the two UUID-only projections' actual acquisition charges. The recheck
last-payload control mutates its real row only after the earlier full proof; the
cancellation control preserves the original lost-response error after an actual
cancel COMMIT. Original predicates, codecs and authority remain with these owners.
Full affected-module regression and current-source qualification are still
required; these controls do not approve a rollout.

The existing canonical case picker now exposes native CREATE/REVISE and human
DUPLICATE proposals. It displays the actual parser fields and the same observed
resource plan submitted to the existing confirmation API. The case read also
returns its bounded, tenant/case-scoped `identity_decision_ids`; another operator
can explicitly select a recorded decision and use the existing review API.
Human duplicate approval reads the current unmasked parser input and checks its
recorded references before enabling submission; rejection does not require this
positive source read. Actual role, source, segregation, version and execution
authorization remain server checks. An uncertain response retains the same
command, key and versions for retry. Account/transport changes unmount old data;
busy commands block dialog dismissal and selection changes. Only a validated
server receipt is shown, and enqueue is never displayed as completed execution.

Native URL submission now reuses `AddListingFromUrlDialog` in this picker,
using explicit unscoped selection or the actual scopes of readable Intakes.
Legacy HeatZone labels are never converted into native UUIDs. The actual
submission receipt reports SUBMITTED only. A URL Intake in
AWAITING_ASSISTED_ENTRY uses the existing `AssistedEntryForm` for typed human
proposals, reason and the displayed risk acknowledgement. Its REQUESTED
receipt never claims parsing/matching is complete. Authorization wait exposes
no manual form; a separately approved manual-source path must first be
classified by the existing owner. URL, entry and identity commands share
`useCanonicalIntakeCommand`; the old decision-local retry lifecycle was removed.

That same Console command owner retains only a closed, nonsecret exact-receipt
reference in tab-local session storage, keyed by the freshly verified account,
server bootstrap tenant and active persona. It captures that reference before
the POST leaves; a failed storage write sends nothing. Raw URLs, reasons,
fields, credentials and the original packet remain outside this browser record.
A new Provider may restore the reference through the original five exact
receipt GETs and their existing response validators. It has no POST sender.
NOT_OBSERVED, current denial and unavailable responses retain uncertainty and
cannot authorize a new key or erase the old reference. Later same-Provider
lease changes do not resurrect a prior command; an existing reference in that
verified namespace blocks replacement until a fresh owner can recheck it.

The original client and BFF carry optional If-Actor-Match / If-Tenant-Match
preconditions. The three original canonical API contexts share one comparison
against the authenticated principal, before storage. These headers can refuse
a changed account or tenant; they cannot select either, replace authentication
or bypass role, resource, source, version or audit checks. The original receipt
namespace remains authenticated tenant/account/operation/resource/key.
Do not add a second receipt registry, retry owner or recovery endpoint.

This receipt reference does not persist partial/raw drafts, a server-acknowledged
intent or an original packet that never reached the server. Those requirements,
the unresolved draft-retention decision and the whole Console storage-error
gate remain open. Local password/BFF/PostgreSQL browser controls use explicit
synthetic accounts and a loopback metadata emulator; they prove no Cloud IAM,
production source admission, human acceptance or release approval.
The transport uses the same account-bound client and existing endpoints.

The same picker now exposes human MERGE/SPLIT proposals for a pending canonical
review case. It requests the existing graph-only planning context; no parser
result, confidence, target UUID or version is invented. Humans explicitly
choose observed active source/target Properties, assign every source edge to
nonempty split partitions, and choose a disposition for every affected
CandidateSite. The plan binds the complete observed Listing closure of all
affected Properties and the exact edges of source Properties. The displayed
plan is submitted through the same captured-command lifecycle and proposal
API; a PENDING_REVIEW receipt never means merge/split has executed. Existing
recorded-decision review and the signed identity executor remain the owners.
The current graph executor does not apply pending parser fields or advance a
native Intake to READY. The existing confirmation owner now permits a fresh
human CREATE/REVISE/DUPLICATE decision only after proving the current case's
completed independently reviewed graph execution, durable result, immutable
audit and match.decided event. The old graph decision stays EXECUTED. The
original parser proposals and current human/source/field/resource authority
are checked again; only the existing identity executor can finish ingestion.
The picker offers this continuation for a URL Intake still in NEEDS_REVIEW;
the server owns eligibility. Never infer a resolution Listing or mark an
Intake READY from the graph job receipt. This continuation has engineering SQL
coverage; browser qualification and human UAT remain open.

The planning closure remains the explicitly selected canonical case context.
The matcher does not invent extra candidate roots to make a graph operation
possible. For an Intake without a case, the existing picker reads a scoped
catalog of actual active Properties and submits the existing human case-creation
API. The human selects roots and supplies confidence, evidence, reason and risk
acknowledgement; target versions are observed, never synthesized. Catalog scope
filtering precedes pagination and each target is independently authorized;
addresses use the existing INTERNAL field mask. An uncertain command retains
the same request and versions through the existing command lifecycle.
Property-only candidates and Listing candidates share the graph repository's
redirect reader, including after a completed merge. Original candidate evidence
is retained; planning and confirmation bind current effective roots and versions.
Before a formal decision is proposed, the same POST accepts an explicit
`append_to_case` reference with its observed case version. The original case
owner appends ranked manual candidate rows and records
`match.manual_context_added.v1` through its canonical audit delivery. Original
outcome, proposer, confidence, signals and candidate evidence remain intact.
Both original and additional targets are independently authorized, including
receipt replay. The command binds the Intake and case versions, rejects any
already-proposed decision, and commits candidates, case version, audit and
receipt together. The same picker form/captured command handles creation and
append; a validated append receipt requires a fresh read before graph planning.
This is a pending-case evidence revision, not a new state machine or decision.

The existing native Intake detail GET now projects its actual resolved Listing,
current revision, effective Property and observed versions through the same
graph resolver. It authorizes both target resources after the Intake; parent
access never grants target access. The picker shows that fresh read separately
from historical matching candidates and queued-command receipts. No parsed
values or source snapshots are inferred by this metadata projection. The same
GET additionally reads saved field values only from the actual current Listing
revision's `effective_values`. Its applied field classification must bind that
Listing, parser run and source snapshot; missing or ambiguous classification
remains unknown and the shared `mask_intake` denies its value at every clearance.
The picker displays these saved fields separately from pending parser/correction
proposals. Current correction values are never substituted for saved facts.
The response is not stored in caches. Browser
qualification must exercise the real production web session: the native picker
is disabled in the older poc-mode browser composition. A poc browser run cannot
attest this native UI flow.

The same detail GET can opt into saved parser/snapshot metadata with
`include_evidence=true`. The original `CanonicalNativeParserRunRepository` and
`NativeIntakeSnapshotMetadataRepository` retain ownership of those records;
`CanonicalIntakeRepository` composes their bounded reads in the existing
same-engine, same-tenant SQL transaction and parser command budget. The
`processing-evidence` page binds the actual Intake version, source, record
references and observation high-water time. It returns at most 25 records;
parser status/version observations may change between reads without changing
the Intake version. Neither path loads object contents, payload fields, storage
credentials or a current deployment configuration. Snapshot generation is a
decimal string when recorded, otherwise unavailable. A recorded hash/generation
or legal-hold boolean is metadata, not proof of current object verification or
the absence of other holds.

The existing `EvidencePanel` renders this native metadata through the same
account-bound read client. It and the existing processing timeline share one
extracted read-page lifetime; neither creates another store, parser, grant or
fallback to the legacy writer. Field values and correction reasons continue to
use the original `mask_intake` policy. An upstream field mask remains protective
at every reader clearance, and both original field layouts conceal their
correction reasons along with their values without altering retained evidence.

Complete scope-catalog selection, actual browser-to-SQL
qualification, stale exact-case adjudication/recovery and load/fairness
qualification of bounded scans remain unfinished. A conflicting earliest case
can stop its phase; errors remain visible and do not authorize bypassing the
case or fabricating a human review. This is **not
release qualified**; engineering checks do not approve cutover or replace CODE,
real human UAT or the release gates.

The existing identity-context GET can explicitly include native parser proposals
with `include_listing_input=true`. For a POSSIBLE_MATCH in NEEDS_REVIEW, the
case owner verifies its actual MATCHING-to-NEEDS_REVIEW transition, immutable
audit and outbox event. The existing parser proof then checks the unchanged
original result, its sequence and chronology. Current human/source authority and
the existing field mask still apply. This read neither approves a decision nor
rewinds the Intake or parser version. The default graph-only context remains
available for existing merge/split cases; native adjudication must request and
prove its parser input rather than treat graph metadata as that proof.

An authorized manager can now use the same CREATE/REVISE confirmation and
`identity-execution` job to adjudicate a POSSIBLE_MATCH. CREATE binds the observed
properties, Listings and source edges of every rejected candidate; REVISE binds
the explicitly selected Listing candidate and its current identity. The worker
preserves the original POSSIBLE_MATCH evidence and parser result, applies the
independently confirmed fields, and records the actual NEEDS_REVIEW-to-READY
transition. Original NEW/REVISION confirmation still uses this same path.
Approval does not supply a future grant: current SQL account/role/source
authority and the bound resource versions are checked again before acceptance
and persistence. A lost-response replay returns the existing durable receipt
without repeating writes.

Human DUPLICATE uses the same proposal/review/admission/executor owners, with a
real independent manager review for an ordinary case. Staff remain proposal-only
within their readable/owned scope; governed steward approval still requires an
implemented data-quality case. Current SQL identities, scopes and immutable
review evidence are checked again before execution. The decision retains its
actual human proposer/reviewer and published V1 event; the separate automatic
exact flow retains its verified service principal and V2 event. A public human
plan cannot borrow the service's exact authority. DUPLICATE does not apply field
proposals or change Listings, Properties, revisions or source edges. Rejection
retains the existing terminal REJECTED contract, requires no positive source or
execution capability, and creates only the required audit delivery work. It
does not reopen the case or fabricate a second actor.

Migration `0029` extends the existing `workflow.decision_policies` vocabulary
with `native_matching_proposal_authority` and protects its version history. It
creates no policies, identities, source permissions or runtime activation.
Service matching authenticates through the existing boundary and consumes an
explicit policy version with a current DATA_OWNER account, role and complete
source/resource corpus scope. The original manual-entry approval and a signed
job token remain separate facts. No deployment credentials or real source-use
approvals have been activated by the engineering integration.
Conflicting source identity targets, including a URL identifying one Listing
while its provider key identifies another, require POSSIBLE_MATCH review. The
shared matcher retains every target and the existing case owner records their
actual versions; corpus order cannot select an automatic EXACT or REVISION.
Native migration `005` extends the existing `identity.match_decisions` proposer
with truthful `native-intake-identity` service attribution for DUPLICATE only.
Human UUID and service attribution are mutually exclusive; service decisions
cannot invent a human reviewer, and the recorded proposer cannot be rewritten.
The existing upgrader preserves the exact installed `001-004` receipt, appends
`005` atomically, and rejects manifest or actor-schema drift without repair.
This schema integration grants no authority. Exact approval and every positive
execution boundary recheck the actual service credential, current DATA_OWNER
source-use authority, parser input, resource versions and identity graph. Cached
receipts cannot supply a revoked grant. A matching-purpose approval must not be recorded as its owner's
human confirmation, and a fabricated human UUID is not a service identity.
The existing `match.decided` publisher retains the published human V1 payload
and uses V2 for service-attributed DUPLICATE rows. V2 requires the established
service principal and null human proposer/reviewer. The same event validator
selects the declared version and checks producer, aggregate and schema reference;
consumer compatibility for unknown optional fields still applies. Execution
ownership remains in the existing worker audit, separately from the original
proposer. Publisher/schema checks do not establish business approval. Engineering
SQL checks cover the actual exact CLI, registered worker, HTTP readback, current
authority and version conflicts, receipt replay and transactional rollback; they
do not activate a source, approve deployment credentials or complete cutover.
The unused `native_intake_match*` experiments, their engineering admission and
configuration, dedicated tests and unpublished proposal event were removed from
the delivery candidate. Historical engineering archives do not authorize their
restoration or establish a supported runtime.

Do not add another matcher, case repository, service registry or save path to
fill this gap. Further native integration must reuse the owners above and replace
the superseded implementation in the same change. NEW/REVISION require the
existing authorized human confirmation and independent executor; unambiguous
EXACT_DUPLICATE follows the established service flow. DATA_OWNER approval still
requires a real current account, role and explicit scope checks.

Keep the operator path until backfill, reconciliation, shadow, canary and the
approved cutover are actually complete. Do not dual-write or silently fall back
between document-store and native SQL Intake records. The local state-machine
fixture in `delivery_toolchain/release/assisted_listing_intake/drills.py` is for
engineering drills only and must not become a product workflow owner.

## 1. Ownership

| Work | Responsible | Approver |
|---|---|---|
| Schema migration and backfill | Data Platform | Data owner + System Design |
| Intake/listing application compatibility | Expansion Engineering | Expansion Product + QA |
| Identity reconciliation | Data Steward lead | Expansion Manager + Data owner |
| Snapshot replay and object checks | External Data | Security + Data owner |
| Cloud SQL/GCS/Tasks/Pub/Sub rollout | Platform SRE | Release authority + Security |
| Authorization/policy rollout | Security Engineering | Security/Privacy |
| UAT and canary acceptance | Product/Expansion Ops | Release authority |
| Irreconcilable record disposition | Data Steward | Governance reviewer |

## 2. Current-to-target mapping

| Current representation | Target representation | Mapping rule |
|---|---|---|
| `ListingPipelineRecord.source_record` | `Intake` + `SourceSnapshot` or assisted-entry evidence | One current row creates one intake; source fields remain immutable evidence |
| `ListingPipelineStatus.RAW` | Intake `NEEDS_REVIEW` or `FAILED` | Validation errors -> `NEEDS_REVIEW`; platform/parser failure -> `FAILED` |
| `PARSED` / `GEOCODED` | Intake `PARSING`/`MATCHING` plus `ParserRun` | Persist parser release/input/output/field confidence |
| `DUPLICATE` | Exact service case, or POSSIBLE_MATCH with actual independent human review and decision receipt | Same existing executor; exact source-key can be system-approved, ambiguous requires human review; no fact/field application or merge |
| `FAILED_HARD_RULE` | Listing/intake `NEEDS_REVIEW` or `QUARANTINED` | Hard-rule reason codes preserved; no candidate |
| `CANDIDATE` created automatically | Listing `ACTIVE` + synthetic historical `PromotionDecision` + Candidate only after review | Existing candidates are grandfathered through reconciliation, not silently treated as compliant |
| `ListingDedupKey.property_key` including rent | Property identity excluding rent | Rent-only differences become listing revisions |
| In-memory identity mapping | `Property`, immutable `SourceIdentityEdge`, optional `PropertyRedirect` | Deterministic exact edges backfilled; ambiguous groups become cases |
| In-memory/SQLite audit/jobs | Cloud SQL target rows; WORM/outbox verification | Preserve original IDs where stable; otherwise record legacy IDs in migration metadata |

## 3. Migration artifacts

Production migration must add:

- Alembic migration implementing `docs/data/ODAY_PLUS_ASSISTED_LISTING_INTAKE_SCHEMA.sql`;
- mapping manifest `migration_id`, source table/adapter, target table, key mapping, transformation version;
- backfill receipt per partition;
- reconciliation findings table or document store record;
- rollback checkpoint and schema compatibility version;
- source replay manifest including snapshot/checksum/parser release;
- UAT and canary evidence packet.

The existing staging migrator records `legacy-tenant-keys-v2` mappings in the
partition's existing INFO reconciliation receipt. Every legacy producer key,
including a UUID-shaped string, is scoped by the actual tenant UUID and resource
kind; a native SQL reference is validated against its real owner instead of
being remapped. Target identity is independent of the batch reference and source
selector. Resume requires an existing controlled binding, not just a matching
primary key. An unversioned or incompatible tenant proof blocks a new batch too;
changing `migration_ref` is not a compatibility migration. Raw legacy keys and
original source history remain recorded in the same versioned manifest.

The migrator's cleanup method is for an explicitly isolated, unadopted staging
copy only. The existing release migration drill and migration CLI share the same
read-only SQLite source/backup proof; the CLI cannot clean a PostgreSQL target or
the original SQLite file. Copy cleanup retains mapping, reconciliation and audit
history and refuses changed or held targets. A copy containing the runtime schema
or same-tenant native job/decision/idempotency history is unsupported by this
migration-only cleanup owner; it must use the original restore controller. This local exercise does not prove
live worker cancellation, publisher fencing, writer authority or section 5.2
rollback. Those remain responsibilities of the original release/runtime owners.

### 3.1 Reconciliation finding schema

```json
{
  "finding_id": "uuid",
  "migration_id": "string",
  "tenant_id": "uuid",
  "source_kind": "legacy_listing|legacy_candidate|snapshot|identity|audit|job",
  "source_id": "string",
  "target_ids": ["uuid"],
  "finding_type": "COUNT_MISMATCH|CHECKSUM_MISMATCH|AMBIGUOUS_IDENTITY|DUPLICATE_CANDIDATE|MISSING_EVIDENCE|INVALID_SCOPE|ORPHAN_REFERENCE|STATE_MAPPING_CONFLICT",
  "severity": "INFO|WARNING|BLOCKING",
  "expected": {},
  "actual": {},
  "owner_role": "DATA_STEWARD|EXPANSION_MANAGER|PLATFORM_SRE|SECURITY",
  "status": "OPEN|RESOLVED|QUARANTINED|WAIVED",
  "resolution_reason": "string",
  "created_at": "date-time",
  "resolved_at": "date-time|null"
}
```

A `BLOCKING` finding prevents tenant cutover. Waiver requires Data owner and System Design approval; Security/Privacy approval is additionally required for evidence/scope/residency findings.

## 4. Execution phases

### Phase 0 — Contract gate

- Merge approved v0.2.0 design artifacts.
- Contract/schema/auth/event tests land before behavior changes.
- Feature flags default off:
  - `assisted_intake_v1_read`
  - `assisted_intake_v1_write`
  - `assisted_intake_v1_shadow`
  - `assisted_intake_v1_promotion`
  - `assisted_intake_v1_events`
- Production configuration rejects memory/SQLite mode.

Exit: OpenAPI, DDL, transition, authorization, and event compatibility tests green.

### Phase 1 — Schema and read-compatible deploy

1. Apply migration to staging using dry-run checksum manifest.
2. Create target tables/indexes/RLS policies; no production writes.
3. Deploy code capable of reading legacy and target data through a compatibility adapter.
4. Record query parity for Listing Inbox and detail views.

Exit: schema checks, RLS/ABAC tests, backup/PITR proof, no destructive change.

### Phase 2 — Backfill and shadow identity

Partition by tenant then source/month:

1. Create Intake for each legacy source record/import row.
2. Create snapshots or evidence placeholders only where source evidence exists; never fabricate raw snapshots.
3. Create Listing and immutable revision/observation rows.
4. Build exact source edges.
5. Run target matcher in shadow. Do not change live identity/candidate behavior.
6. Create `MatchCase(POSSIBLE_MATCH)` for ambiguous groups.
7. Backfill assignments/SLA only for active review work.
8. Backfill audit references to legacy evidence.

Proof per partition:

- source count = mapped + quarantined + documented excluded;
- target IDs unique per tenant;
- revision counts and fingerprints;
- no identity redirect cycles;
- candidate uniqueness;
- snapshot object count/size/checksum;
- audit count/hash continuity;
- unresolved blocking findings = 0 before canary.

### Phase 3 — Historical candidate reconciliation

Existing automatically created candidates are classified:

| Condition | Disposition |
|---|---|
| Exact listing/property identity, required gate data present, no duplicate candidate | Create `PromotionDecision(status=COMPLETED, decision_type=LEGACY_RECONCILED)` with migration actor and evidence; retain candidate |
| Required fields missing | Candidate `SCREENED`/blocked; create review task and finding |
| Duplicate active candidate for same tenant/property/format | Quarantine all but no automatic deletion; manager decides |
| Ambiguous identity | Candidate remains bound to historical property reference; create match/reassignment review |
| Missing source evidence | Retain candidate if operationally required but mark lineage `PARTIAL`; block claims of fully verified promotion |

No migration script invents a human approver. `LEGACY_RECONCILED` records explicitly identify migration authority and remain distinguishable from post-cutover approvals.

### Phase 4 — Shadow processing canary

- Enable `assisted_intake_v1_shadow` for internal test tenants and approved sources.
- Legacy path remains authoritative; target path runs side by side without external events or candidate creation.
- Compare source-policy outcome, parser values/confidence, identity outcome, listing revision, queue routing, and API projection.

Acceptance metrics over at least 7 days or 10,000 rows, whichever is later:

- 100% tenant/scope isolation tests pass;
- 100% unknown/blocked sources fail closed;
- 0 ambiguous auto-merges;
- 0 automatic candidate promotions;
- exact duplicate agreement >=99.9%; remaining differences reviewed;
- material field parity >=99.5%; all address/rent/area differences explained;
- snapshot checksum reconciliation 100%;
- audit/outbox loss 0;
- p95 latency and queue-age within proposed SLO;
- blocking findings 0.

### Phase 5 — Write canary

Tenant/source rollout units:

1. Internal tenant, assisted-entry-only source.
2. Internal tenant, one approved retrieval source.
3. One low-volume production tenant.
4. 5%, 25%, 50%, 100% eligible tenants.

`assisted_intake_v1_write` makes target Intake/Listing authoritative. Legacy writes are disabled for that tenant/source; do not use indefinite dual-write. A temporary change-data capture/compatibility projection may feed legacy readers, but only target is authoritative.

Promotion remains separately gated by `assisted_intake_v1_promotion` after identity/review UAT.

#### Legacy writer wiring status

This is partial engineering integration, not a completed or approved cutover.
`DurableFeatureFlagRegistry` still refuses to enable `assisted_intake_v1_write`
with `INTAKE_FLAG_CONSUMER_NOT_INTEGRATED`. The HTTP and worker commands that write
Intake cases are now wired, and a case stopped by the cutover can be queued again
(see the end of this section). That alone does not lift the refusal. Keep it until the
commands with no recorded source are decided and the release authority approves the change.

The tenant comes from the verified service and the source from the stored row's
`sourceId`, never from the request. The check runs after an existing receipt has
been replayed and before the first change. Inside the business transaction the
flag row stays locked until commit, so an activation either waits for an admitted
legacy write or makes the next one refuse.

| Condition | Result |
|---|---|
| Active for the tenant and source | 409 `LEGACY_INTAKE_WRITE_RETIRED`; no Intake, Listing, job, business audit or receipt change. The route's authorization access log still records the attempt. |
| Absent, disabled, expired, or bound to another tenant or source | Original legacy behavior |
| Flag owner missing, corrupt, uninitialized or on another SQL engine | 503 `INTAKE_WRITE_POLICY_UNAVAILABLE`; no change. An HTTP command records one denial with that reason |
| The database rejects the flag read, for example an SQL error or a lock timeout | No change, and an HTTP command records one denial. Operator correct, decide, retry, promote, merge and archive answer 503 `FEATURE_FLAG_STORE_UNAVAILABLE`. Other writers keep 503 `INTAKE_WRITE_POLICY_UNAVAILABLE` |
| Completed command repeated with the same key | Original receipt, under current authorization |

| Legacy writer | Status | Notes |
|---|---|---|
| Operator correct, decide, retry, promote | Wired | A revise or duplicate decision also checks its target Listing's source |
| Operator convert, merge, archive | Wired | They write Listing rows, which this flag makes target-authoritative. Merge checks both rows |
| Operator geocode adoption onto an existing Candidate | Wired | It rewrites the linked Listing and address |
| `assisted-listing-intake` worker | Wired | Checked before the first stage and again in each save transaction. A moved source is dead-lettered once; an unavailable owner uses the existing three-retry limit. The case keeps its last stage |
| Batch submission, `POST /api/v1/jobs` with `batch-listing-intake`, in `apps/api/oday_api/main.py` | Wired | Source is always `SRC-BATCH-IMPORT`, never the payload. Checked after authentication, tenant and per-row scope, in one transaction with the job insert. A key that already reserved a job replays that job |
| Batch execution, `handle_batch_listing_intake` in `apps/worker/oday_worker/handlers.py` | Wired | Checked before the first row, per row, and again before the commit; see below |
| Job retry, `POST /api/v1/jobs/{job_id}/retries` in `apps/api/oday_api/main.py` | Wired | A different route from the V1 `/retry` below. An `assisted-listing-intake` job uses its Intake's recorded source, a batch job uses `SRC-BATCH-IMPORT`. Refused before the job, its payload, the Intake or the retry audit changes. Other job types are not retryable here |
| Operator URL submit | No new writes | Creation is already retired; it only replays receipts |
| V1 workflow commands in `apps/api/app/routes/listings.py` | Wired | Listed command by command in the next table |
| Local Operator composition (`require_live_data=False`) | Not wired | Fixture use only; it has no verified tenant to match |
| Candidate review result, geocode search receipts, geocode adoption that creates a Candidate | Outside this flag | Review state belongs to Network Review, and the geocoder is not an Intake source |
| Test-only reset | Outside this flag | Mounted only behind the test reset gate |

Batch execution:

- A batch queued before the cutover and run after it is dead-lettered on its first
  attempt with `LEGACY_INTAKE_WRITE_RETIRED`. No row, completion audit or partial
  receipt remains, and every item is marked not retryable.
- On PostgreSQL the first check holds the flag row until the commit. An activation
  waits for an admitted batch, and a batch that starts later is refused.
- An unavailable flag owner uses the existing three retries. Its items stay
  retryable, so the retry command works once the owner is readable again.
- A batch with legacy checkpoints or landed rows is still sent to drain
  (`LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED`) before this check is reached.

The in-memory composition has no SQL transaction, so it checks once more just
before the completion audit goes to WORM. That write decides the outcome. If its
result is unknown, the batch stays pending and the next attempt settles it:

| Completion event in WORM | Source cut over since | Result |
|---|---|---|
| Present | Yes or no | The batch was admitted before the cutover. Its rows and that same event land exactly once |
| Proven absent | No | The event is written and the batch completes |
| Proven absent | Yes | No event and no rows. The pending state is cleared and the job is dead-lettered |
| Still unreadable | Yes or no | Stays pending; nothing is written |

An unavailable flag owner also leaves the pending state unchanged. If such a batch
is already dead-lettered when the source moves, the retry command is refused like
any other, and the pending state is kept. Disabling the flag and retrying then
completes it once. PostgreSQL has no such state: rows, job status and the audit
outbox commit together.

V1 commands in `apps/api/app/routes/listings.py`. The check runs in the command's
own transaction, before the first change. When the retained documents hold no
such row and the native SQL graph does, the native owner handles the command and
this check does not apply.

Keep this lock order: the flag row first, then the durable audit chain. Flag
administration takes them in that order, and every V1 check locks the flag row
even while the flag is off. `requestCandidatePromotion` and `retryJob` therefore
write the access record before their transaction and check the grant again under
the row locks. A grant lost in between is denied, and that denial is recorded
after the rollback. A refused command keeps its access record. The generic
`/retries` route follows the same rule for an `assisted-listing-intake` job.

Operator correct, decide, retry, promote, merge and archive check the grant again
inside their transaction and record it there. They lock the flag row just before
that record, after the Intake row, so they follow the same order. The refusal still
comes after the grant and after a receipt replay: a denied caller gets the ordinary
denial whatever the flag says. Before this, all six deadlocked with a flag change in
isolated PostgreSQL tests, and either the command answered 503 or the flag change
was aborted.

These audit gaps are closed in engineering, tested through the HTTP routes on
isolated PostgreSQL only. The first two rows concern those six Operator commands:

| Gap | Before | Now |
|---|---|---|
| The grant is lost after the route's check and before the locks | 403, but the denial rolled back with the command | 403, no business change, and one denial record written after the rollback |
| The database rejects a flag read inside the transaction | 500 on the first read, because PostgreSQL accepts nothing more in that transaction; 503 without a denial record on the second | 503 `FEATURE_FLAG_STORE_UNAVAILABLE`, no business change, and one denial record. A caller without the grant still gets the ordinary 403 |
| The denial found under the locks by `requestCandidatePromotion`, `retryJob` or the generic `/retries` route cannot be written | 500 instead of the 403 | The 403 stays, no business change, and the API logs the failure |
| The flag owner is missing, corrupt or uninitialized, on any wired HTTP writer | 503 without a denial record | The same 503 with one denial record |

`deferred_denials` in `intake_authorization.py` is the only place that holds a denial
until the outermost transaction has ended and released its locks. The Operator, V1,
generic job and all three canonical routers use it. Never write a denial on another
connection while the command is open: the command may hold the audit chain. If the
denial cannot be written, the refusal and its status stay the same and the API logs
`denial audit failed` with the actor, action, resource and reason. That log line means
no denial record exists.

Allowed records still commit with the business write. `requestCandidatePromotion`,
`retryJob` and the generic `/retries` route recorded their attempt before the
transaction, so their repeated check adds a record only when it denies.

An unusable flag owner is recorded by `recorded_flag_refusals` in
`network_listings.py`, next to the check that refuses. A new HTTP writer must run its
check inside it. The record names the row the command was about to write. A command
with no recorded row, such as a batch, is recorded against `listing_collection` in the
caller's tenant. A refused batch submission is recorded as `create` and a refused batch
retry as `update`.

These refusals leave no such denial record:

- The two workers have no caller to deny. The job records its error and retry state.
- The canonical identity routes do not read this flag.
- The canonical Intake GETs depend on `assisted_intake_v1_read`, not on this flag, and
  write nothing. When the API is composed without the same-engine flag owner they answer
  503 `FEATURE_FLAG_STORE_UNAVAILABLE` before any grant is decided.

The canonical Intake GETs check the grant inside their own SQL transaction, and now use
`deferred_denials` as well. Before this, every refusal found there lost its denial record,
whether the cause was the flag or the caller's own grant. When the database rejected the
flag read, the request answered 500. Measured through the routes on isolated PostgreSQL:

| Read in `canonical_intakes.py` | Before | Now |
|---|---|---|
| Detail, `processing-evidence`, `processing-history`, parser fields, submission receipt, assisted-entry receipt | 403 or 503 without a denial record; 500 on a rejected flag read | The same 403 or 503 with one denial record; 503 on a rejected flag read |
| List, collection check | One denial record, because it runs before the transaction | Unchanged |
| List, a row refused after the collection was allowed | 403 without a denial record | 403 with one denial record |

These reads use a fixed snapshot. If a flag change commits while one is running, the read
cannot establish the flag, answers 503 and records one denial. The caller can repeat it.

The native part of the V1 routes in `listings.py` had the same gap. All 20 entries below
run in `native_workflow_unit`, which now holds the denial in `deferred_denials` and writes
it after the refused transaction. The Intake action matrix still names its own refusal. The
scope, role and workflow registry checks raise without a record, so the unit adds one for
any other 403, with `view` for a GET and `update` for a command. Statuses and codes are the
same. Measured through the routes on isolated PostgreSQL with synthetic data, for a caller
outside the scope, a caller without the role, and an account the workflow registry refuses:

| Entry | Denial records before | Now |
|---|---|---|
| `getJobReceipt`, `getIntakePromotionDecision`, `getPromotionDecision` | None. An outside scope never wrote one; a missing role or ownership wrote one that rolled back | One |
| `requestCandidatePromotion` | None, for the same two reasons | One |
| `retryJob` | None. The scope and role checks never wrote one | One |
| `reviewPromotionDecision`, including `SELF_REVIEW_DENIED` | None, never written | One |
| `listInitialAssignmentTargets`, `assignIntake`, `claimAssignment`, `listAssignmentTransferTargets`, `transferAssignment`, `completeAssignment` | None, never written | One |
| `pauseSla`, `resumeSla` | None, never written | One |
| The six `/receipt` observers of `assignIntake`, `claimAssignment`, `transferAssignment`, `completeAssignment`, `pauseSla` and `resumeSla` | None, never written | One |

Allowed records keep their time and number: one for each allowed attempt on the five
matrix entries (`requestCandidatePromotion`, `retryJob` and the three reads), none on the
others. They commit or roll back with the transaction, so a stale version still leaves
none. The native unit reads no rollout flag, so holding the audit chain there cannot wait
on the flag row. Keep it that way: read a flag before the first access record.

The retained part of the V1 entries now leaves the same record. One request dependency in
`listings.py`, `retained_access`, holds the denial in `deferred_denials` and writes it after
every transaction the entry opened. An entry names its stored row with `access.concerns`
before its first own check, and passes `access.audit` to the shared matrix, so a request
never leaves two denials. Statuses, codes and business data are the same. Measured through
the routes with synthetic rows: the causes in the table on process-local rows, and a scope
and a role refusal of every Intake command on isolated PostgreSQL. The score job causes were
tested on PostgreSQL only:

| Retained entry | Refusals raised outside the matrix, no denial record before | Now |
|---|---|---|
| `getIntake` | The row is in another tenant | One |
| `proposeCorrection` | Another tenant; the case left the scope before the locks; `FIELD_MASKED` | One |
| `assignIntake` | Another tenant; outside the scope; no role; the workflow registry refuses the actor or the target | One |
| `cancelIntake` | Another tenant; the case left the scope before the locks | One |
| `quarantineIntake` | Another tenant; outside the scope; no role | One |
| `reopenIntake` | Another tenant; `SELF_REVIEW_DENIED` | One |
| `requestCandidatePromotion`, `getIntakePromotionDecision` | Another tenant | One |
| `getPromotionDecision` | The decision is in another tenant; its Intake is missing | One |
| `reviewPromotionDecision` | The decision or its Intake is in another tenant; the Intake is missing; outside the scope; no role; `SELF_REVIEW_DENIED`; `TEST_CONTROL_DENIED` | One |
| `retryJob` | The job or its Intake is in another tenant; for a score job, the caller is not an approver | One |
| `getJobReceipt` | The job is in another tenant | One |
| `getIdentityDecision` | The decision is in another tenant | One |
| `reviewIdentityDecision` | The decision is in another tenant; outside the scope; no role; `SELF_REVIEW_DENIED`; `FIELD_MASKED` | One |
| `requestIdentityDecisionReversal` | The decision is in another tenant; outside the scope | One |
| `claimAssignment`, `transferAssignment`, `completeAssignment` | The assignment or its Intake is in another tenant; the Intake is missing; outside the scope; no role; the workflow registry refuses | One |
| `listAssignmentTransferTargets` | The same, without the role check, which it does not have | One |
| `pauseSla`, `resumeSla` | The SLA or its Intake is in another tenant; the Intake is missing; outside the scope; no role; the workflow registry refuses | One |
| `previewXlsxBatch`, `commitXlsxBatch` | The submitted scope is not the caller's | One, against the collection |
| `listSavedViews`, `createSavedView` | No role | One, against the collection |
| Every entry behind `require_actor` | The caller has no tenant scope, or the tenant or subject is not a UUID | One, against the collection |

A scope or role refusal by the shared matrix already left one record on the other entries
and still does. `listInitialAssignmentTargets` and the six `/receipt` observers have no
retained part; they answer 404 there. A few checks are repeated inside a command after an
earlier one has already refused the same cause: the field mask, `SELF_REVIEW_DENIED` on an
identity decision, and the tenant of a score job or of a promotion read through its Intake.
No test reaches the repeats. They raise inside the same dependency, which records any 403.

Access records of a V1 Intake, allowed or denied, now read `intake/<intake_id>`. Before,
the matrix wrote `listing` without an ID, because V1 rows carry `intake_id` and not `id`.
`_access_target` in `intake_authorization.py` decides this for every route. A Listing or
Candidate that remembers its Intake has its own ID and keeps its own name. Records
written before this change are not rewritten; search those by caller, time and
correlation ID. Cross-tenant waivers still match a V1 Intake by the type `listing`, as
they did before, so the new name neither opens nor closes a waiver.

A row or request that belongs to no stored Intake is named by what it does concern, on
allowed and denied records and when the flag owner is unusable:

| Request | Recorded target |
|---|---|
| `decideMatchCase` | `match_case/<match_case_id>` |
| `mergeProperties` | `property/<target_property_id>` |
| `splitProperty` | `property/<source_property_id>` |
| `unmergeProperty` | `identity_decision/<original_decision_id>` |
| An identity decision, assignment or SLA with no linked Intake | `identity_decision/<id>`, `assignment/<id>` or `sla_instance/<id>` |
| `submitUrlIntake`, `submitIntakeBatch`, `previewXlsxBatch`, `commitXlsxBatch`, and any other create request | `listing_collection`. Nothing is stored yet, so there is no identifier |

A merge names only its target Property; the source Properties are in the proposal.
`_waiver_target` keeps every cross-tenant waiver matching by the older type and ID, so
these names do not open or close one either.

Listing import, candidates, and address correction or rollback are not Intake entries, but
each of their own 403s now leaves one denial too:

| Entry | Refusal | Recorded by |
|---|---|---|
| `POST /listings/import`, `POST /listings/import-jobs`, `GET /listings/candidates` | No verified principal; no verified tenant; the tenant header does not match | `_listing_repository`, against `listing_collection` |
| Address correction, rollback | The caller has no tenant; the address or correction has no tenant, or is in another one | The address checks, as before, against `address_location/<address_id>` |

The three repository refusals record the verified caller and tenant, or `anonymous` and no
tenant. The tenant claimed in the request header is never recorded. `_repository` itself
records nothing, because the retained V1 entries that use it already record every 403. If
the denial cannot be written, the 403 stands and the API logs `denial audit failed`.

The three native routers (`canonical_intakes.py`, `canonical_match_cases.py` and
`canonical_identity_decisions.py`) share one projection,
`native_intake_authorization_resource`. It copies the row's own key into `id`.
`_access_target` now compares `id` with those keys and records the kind of the row, on
allowed and denied checks. It never reads a type that the row or the request states:

| Native row | Recorded before | Recorded now | Waiver matched by (unchanged) |
|---|---|---|---|
| Intake | `intake/<intake_id>` | The same | `intake` |
| CandidateSite, with or without its legacy `listing_id` | `listing/<candidate_site_id>` | `candidate_site/<candidate_site_id>` | `listing` |
| Listing, with or without a Property | `listing/<listing_id>` | The same | `listing` |
| Property | `listing/<property_id>` | `property/<property_id>` | `listing` |

A cross-tenant waiver therefore opens and closes exactly what it did before. A waiver
written for `property` or `candidate_site` opens nothing. Records written before this
change are not rewritten. To find an older Property or CandidateSite check, also search
`listing/<id>` with that identifier.

Two of the three routers also lost denials, because they wrote them inside the transaction
that the refusal rolled back, or not at all. One wrapper, `_recorded_access` in
`canonical_match_cases.py`, now holds them for every entry of all three routers. Statuses, codes
and business data are the same. Measured through the routes on isolated PostgreSQL with
synthetic data, for a caller outside the scope and a caller without the role:

| Entry | Denial records before | Now |
|---|---|---|
| Match case: read, create, receipt, property options | None, rolled back | One, against the Intake, Listing or Property that was refused |
| `submitCanonicalIntake` | None, rolled back | One, as `create` on `listing_collection` |
| `cancelCanonicalIntakeAuthorizationWait` | None, rolled back | One, against the Intake |
| Source policy recheck, assisted entry completion, and the withdrawal of either | None, never written | One, against the Intake |
| Any entry of both routers, when the caller's subject or tenant is not a UUID | None, never written | One, against `listing_collection`. The Intake in the path was never read, so it is not named |

A refused command leaves only its denial. The allowed checks before it roll back with it.

Every access check of the three routers, and where it runs. "In" means inside the entry's own
SQL transaction, so the allowed record commits or rolls back with it:

| Entry | Recorded checks, in order | Position |
|---|---|---|
| Intake list | The collection; each returned Intake | Before; in |
| Intake detail | The Intake; its resolved Listing; that Listing's Property | In |
| Processing evidence, processing history, parser fields, assisted entry receipt | The Intake | In |
| Submission receipt | The collection; the Intake that the receipt names | In |
| Submit | A create on the collection; a replay also checks the stored Intake | In |
| Cancel an authorization wait | The Intake | In, after its row lock |
| Source policy recheck, assisted entry completion, withdrawal of either | The Intake | In, after its row lock |
| Property options | The Intake; each offered Property | In |
| Match case read, create and receipt | The Intake; each candidate Listing and Property. A receipt that is not observed checks only the Intake | In, after the case and Intake locks |
| Identity planning, propose, review, decision, proposal and review receipts | The Intake; each Property, Listing and CandidateSite of the plan. The proposal receipt checks the Intake twice | In, after the case and Intake locks. The decision read and the review receipt take none |
| Identity job read and cancellation | The Intake | In. The cancellation locks the job, case and Intake first |

A recheck, an assisted entry completion and a withdrawal check the caller twice: the verified
caller of the request, then the current SQL account. Only the first writes an allowed record,
so an attempt leaves one. If the second refuses, the allowed record rolls back and one denial
remains. Measured through the routes on isolated PostgreSQL with synthetic accounts, for the
recheck, the completion and both withdrawals:

| Attempt | Before | Now |
|---|---|---|
| Accepted | No access record | One `update` on `intake/<intake_id>`, with one business audit and one event |
| Same key and content again | No access record | One more access record. No business audit, event or other row changes |
| Same key, other content; or a stale version | 409, no access record | The same |
| Refused by the role, or by the SQL account after the first check | One denial | The same, and no allowed record |
| A failure after the check | 503, no change | The same, and no allowed record |

These answers now hold for every entry of the three routers:

| Case | Answer | Record |
|---|---|---|
| The router receives a caller that is not authenticated | 401, with the same code as before | One denial for `anonymous` on `listing_collection`. The claimed account and tenant, and the unread resource of the path, are not named. The identity router used to name all three; the other two recorded nothing |
| The subject or tenant is not a UUID | 403 | One denial on `listing_collection` |
| The Intake, case or decision is in another tenant, or does not exist | 404, the same answer for both | None. Whether the row exists elsewhere is not established |
| The access record cannot be written | 503 `CANONICAL_AUDIT_UNAVAILABLE`, no change. Before, Intake and case entries answered 500 | None |
| The app is composed without any audit log | Unchanged: the identity router answers 503 `CANONICAL_IDENTITY_AUTH_AUDIT_UNAVAILABLE`; the Intake and case routers carry on without a record. `main.py` always composes one, so this only concerns a test or a new composition | None |
| Another request appended to the audit chain at the same time | 409, and the caller can repeat it. The identity router used to answer 503 | None |

**Lock the rows first, then take the audit chain.** An access record holds the chain until the
transaction ends. All native commands lock the case, then the Intake, then write the first
record. Three case entries and the cancellation of an authorization wait took the chain first,
so two API instances could deadlock with a command that held the row. They now lock first, in
`_case_parent` and `cancellation_context`. A match case receipt that is not observed locks
nothing, so it answers while its command is still open. These entries read no write flag; an
entry that reads a flag must still do so before its first record.

Known limits:

- When an `AuthenticationBoundary` is active, it rejects a bad or missing credential before the
  router has a caller. That 401 belongs to the boundary's own authentication audit, and leaves
  no access record here.
- A recheck, completion or withdrawal must finish in 750 ms, which now includes waiting for the
  audit chain. A busy chain can therefore cause a 409. The same key can be sent again.
- A CandidateSite has the region of its own Property, so a scope refusal normally stops at
  the Property. Its own refusal was tested with the region withheld from the projection.

| V1 command | Row whose source is checked |
|---|---|
| `proposeCorrection`, `cancelIntake`, `quarantineIntake`, `reopenIntake`, `assignIntake` | The Intake |
| `claimAssignment`, `transferAssignment`, `completeAssignment`, `pauseSla`, `resumeSla` | The Intake linked to the Assignment or SLA |
| `requestCandidatePromotion` | The Intake, including an older Operator document |
| `reviewPromotionDecision` | The Intake. An approval also checks the target Listing, because it rewrites that row |
| `reviewIdentityDecision`, `requestIdentityDecisionReversal` | The Intake linked to the decision. A decision with no linked Intake has no source |
| `retryJob` (`POST /api/v1/jobs/{job_id}/retry`), including score jobs | The Intake linked to the job |
| `submitIntakeBatch`, `commitXlsxBatch` | None. The rows record no source; a submitted `source_id` is only the submitter's claim |
| `decideMatchCase`, `mergeProperties`, `splitProperty`, `unmergeProperty` | None. These proposals name no Intake |
| `submitUrlIntake` | Not checked. Creation is retired (`LEGACY_URL_CREATE_RETIRED`); it only replays receipts |
| `createSavedView`, `previewXlsxBatch` | Not checked. They write no Intake, Promotion, Assignment or SLA |
| Listing import and address correction or rollback | Not checked. They write Listing or address rows, not Intake cases. Whether they must also stop at cutover is undecided |

**Commands with no recorded source are not stopped by a tenant/source binding.**
They refuse only when the flag owner is unavailable. Do not activate a unit on
the assumption that they stop. Each remaining gap needs a Data owner decision:

| Command | Entry point in `listings.py` | Remaining gap |
|---|---|---|
| `submitIntakeBatch` | `submit_batch` | New rows keep no source, so they stay writable after a cutover. The submitted `source_id` is only a claim |
| `commitXlsxBatch` | `commit_xlsx_batch` | Same as above |
| Later V1 commands on those rows | The Intake, Assignment, SLA and promotion commands above | They read the row's null source and are admitted |
| `decideMatchCase` | `decide_match_case` | The proposal names no Intake or source |
| `mergeProperties`, `splitProperty`, `unmergeProperty` | `merge_properties`, `split_property`, `unmerge_property` | The proposal names properties, which may combine several sources. Which source decides is undefined |
| `reviewIdentityDecision`, `requestIdentityDecisionReversal` | The routes with those operation IDs | Checked only when the decision is linked to an Intake. A decision from the proposals above is not |
| `POST /api/v1/jobs` batch | `main.py`, not `listings.py` | The check works, but `SRC-BATCH-IMPORT` covers every provider. Binding a real provider does not stop its batch rows |

The V1 router reads the flag owner that `main.py` publishes as
`app.state.feature_flag_registry`, or the persistence bundle's when that is not
set. An app that sets neither is not wired. The local non-PostgreSQL composition
reads the same policy but has no shared SQL transaction, so it does not prove
concurrency.

Source identifiers are compared exactly; no alias table exists. These stored
values do not identify a source in `intake.source_registry`, so a binding for the
real source does not stop legacy writes to them:

| Stored `sourceId` | Origin | Effect |
|---|---|---|
| `SRC-591`, `SRC-RAKUYA`, `SRC-HOUSEFUN`, `SRC-AGGREGATOR`, `SRC-SYNTHETIC` | Code registry in `assisted_intake.py` | Matches only if the governed registry row uses the same text. The staging migrator registers only `SRC-591` and `SRC-BROKER` by default, and no live registry was read, so equality is unproven |
| `SRC-BATCH-IMPORT` | Every batch import row | One value covers all providers; the row's own source is not recorded here |
| `SRC-UNKNOWN` | Unregistered hosts | Different real sources share one value |
| Null or missing | V1 batch submissions, V1 match, merge, split and unmerge proposals, and some older rows | Never matches a binding |
| `geocode.primary_api` | Listings created by geocode adoption | Names the geocoder, not the listing's source |

Resolve these with the Data owner before any unit is bound. Do not infer a mapping.

Rollback of this check, before target authority: disable the flag through the
existing administration route. Legacy writes resume on their next transaction,
and refused commands left nothing to undo. Jobs dead-lettered while the flag was
active do not resume by themselves. List them by `LEGACY_INTAKE_WRITE_RETIRED` in
the job error. Submit a dead-lettered batch again with a new idempotency key; it
left no rows, and its items are not retryable.

Queue a single case again with the existing retry command, once per case: Operator
`POST /intake/{intake_id}/retry`, or `POST /api/v1/jobs/{job_id}/retries`. Both need the
ordinary retry permission and an `Idempotency-Key`. The worker then starts again from the
beginning.

| Case stage | When the retry command accepts it |
|---|---|
| `FAILED`, `READY`, `NEEDS_REVIEW`, `AWAITING_ASSISTED_ENTRY` | As before |
| `SUBMITTED`, `CHECKING_IDENTITY`, `CHECKING_SOURCE_POLICY`, `RETRIEVING`, `PARSING`, `MATCHING` | Only when the case has a durable job, that job names the same tenant and case, it ended as `FAILED`, and the recorded failure is not marked as not retryable |
| Any other stage | Refused, whatever the job says |

| Refusal | Result |
|---|---|
| The source is still cut over | 409 `LEGACY_INTAKE_WRITE_RETIRED` |
| The flag owner is unusable | 503 `INTAKE_WRITE_POLICY_UNAVAILABLE`, or 503 `FEATURE_FLAG_STORE_UNAVAILABLE` from the Operator route when the database rejects the read |
| The job is queued, running, succeeded, cancelled or partial | 409 `INTAKE_JOB_NOT_RETRYABLE` |
| The failure is marked as not retryable | 409 `INTAKE_FAILURE_NOT_RETRYABLE` |
| The job belongs to another tenant or case | Operator route 422 `INTAKE_JOB_BINDING_REQUIRED`; job route 404 |

A refusal changes neither the case nor the job. The same key returns its first receipt, and
of several keys sent together only one queues the job.

`READY`, `NEEDS_REVIEW` and `AWAITING_ASSISTED_ENTRY` do coexist with a `FAILED` job: a
correction moves the case on and leaves its job alone. The command then accepts the retry.
It would accept a `PARTIAL` job in these stages too, but only batch jobs end that way.

The retry reads the source again and keeps the corrections. `accept_parsed_fields` in
`network_listings.py` is the one rule for this, used by the synchronous retry and by the
`assisted-listing-intake` worker. It runs before the required-field check and matching, so
both use the corrected values:

| After the retry | What the case holds |
|---|---|
| A field a person corrected | `correctedValue` and `correctionReason` as they were, beside the values of the new page. If the new page has no such field, the correction stays and `sourceValue` and `normalizedValue` are empty |
| The source answered and the case was matched, or still lacks a required field | The new stage, and no `failure` |
| The source failed again | `FAILED` with the latest `failure`; the corrections stay |
| The save is refused: cutover, lost job lease, or a change made meanwhile | The stored case as it was. After a change made meanwhile, the worker's next attempt reads that change |

A case whose retry succeeded before this rule existed may still show the earlier failure and
lack the corrected values. Nothing repairs those rows; the correction is in the audit trail.

The list and detail responses carry `retryAvailable`. The inbox text, its buttons, the
detail screen and the inbox filter all use this one answer. `retry_availability` in
`network_listings.py` computes it from the rules the command runs, `_retryable_job` and
`_cut_over`, and from the caller's own grant:

| `retryAvailable` | Meaning |
|---|---|
| `true` | The command would queue the case's durable job again for this caller now |
| `false` | The source is cut over, the command would refuse the job or the caller, or the case has no durable job |
| `null` | The job or the cutover flag could not be read. The API logs `retry availability is unknown`, and the screens offer no retry |

For `FAILED` and the unfinished stages the retry is the row's main button. In the other
stages the person's next step, such as `覆核`, stays the main button and `重試` is a second
one. The badge on the detail screen reads `可自動重試`, `不可直接重試`, or `重試狀態尚未提供`.

| Inbox filter `retryable` | Lists |
|---|---|
| `true` (可重試) | Cases whose `retryAvailable` is `true` |
| `false` (不可重試) | Cases that failed, by their recorded failure, stage or job, and whose `retryAvailable` is `false` |
| On neither side | Cases that did not fail, or whose job has succeeded since; an unreadable job or flag; a case whose failure is masked for this caller |

A normal case is therefore not listed under 不可重試, although its own row shows that text.
A caller without the retry grant gets nothing from `true`, and from `false` only cases whose
failure or `FAILED` stage the row already shows; a stopped job is not revealed.

The answer is a snapshot, and the command decides again. If the source is cut over after the
page was read, pressing the button answers 409 or 503 as above and changes neither the case
nor the job. The read opens no transaction, so it takes no lock on the flag row: it neither
waits for a flag change nor blocks one.

Each read loads the tenant once (`read_intakes`), reads the linked jobs together, 500 per
statement, and reads the flag once per distinct source. Without the filter only the rows of
the page are asked about; with it, every row the other filters kept. The number of flag and
job reads does not grow with each case.

If a response is lost, pressing again sends the same key, so the job is queued once. After a
page reload the key is new, and the command then answers 409 because the job is already
queued.

This is tested with component tests and through the HTTP routes on isolated PostgreSQL
only. It has not been run in a browser or in a shared environment.

After target authority, section 5.2 applies instead and legacy writes must not be
resumed this way.

### Phase 6 — Event and promotion enablement

- Enable transactional outbox and Pub/Sub consumers after replay/DLQ tests.
- Enable promotion for a canary tenant after two-person review, duplicate-candidate constraint, lost-response replay, and SiteScore compensation tests pass.
- Remove automatic `ListingPipeline` candidate creation.

### Phase 7 — Cutover and legacy removal

- Target read/write/events/promotion enabled for all eligible tenants/sources.
- Legacy fixture/source-stub remains CI/test-only and cannot be selected by production config.
- Remove legacy runtime write paths only after 30-day stable watch window and rollback checkpoint expiry.
- Retain migration mappings, reconciliation, and legacy evidence per retention policy.

## 5. Rollback

### 5.1 Trigger

Immediate kill-switch/rollback if any occurs:

- cross-tenant or field-classification breach;
- unknown/prohibited source retrieval;
- ambiguous auto-merge or automatic promotion;
- audit/WORM loss for a high-impact decision;
- duplicate active candidate invariant violation;
- unreconciled SQL/GCS checksum mismatch;
- error budget exhausted or queue age critical for 30 minutes;
- data-loss or restore failure.

### 5.2 Mechanism

- Disable per-tenant/source flags and stop new Cloud Tasks.
- Keep target data read-only; do not delete evidence.
- Drain/park in-flight tasks at checkpoints using cancellation/fence version.
- Disable event publication; retain outbox rows.
- For pre-authoritative shadow/canary, resume legacy authoritative path.
- After target authority, rollback uses the last compatible application version against target schema; it does not reverse committed business decisions automatically.
- Identity/promotion changes are reversed only through their approved reversal state machines.
- If database restore is required, follow the reliability contract restore order and reconcile from WORM/outbox/snapshots.

Rollback evidence: trigger, actor, flag versions, task counts, last committed aggregate versions, outbox range, snapshot manifest, reconciliation results, customer/tenant impact, and release-authority approval.

## 6. Release authority and approvals

| Gate | Approval required |
|---|---|
| Contract artifacts | System Design, Product, Security, Data, Platform, QA |
| Source retrieval | Source owner, Legal/Commercial, Security |
| Staging migration | Data owner, Platform SRE, QA |
| Shadow canary | Product, Expansion Ops, Data, QA |
| Production write canary | Release authority, Platform SRE, Security, Product |
| Candidate promotion | Expansion Product, Security, QA, Release authority |
| 100% cutover | Release authority plus all P0 contract-group approvals |
| Legacy removal | Product, Architecture, Data, Platform, QA |

## 7. Required tests/evidence

- DDL migration up/down or forward-compensation test and checksum manifest;
- tenant RLS + backend ABAC matrix tests;
- source fail-closed tests;
- first submission, exact duplicate, changed-rent revision, ambiguous match, malformed row, timeout/retry, quarantine, correction lineage;
- merge/split/unmerge cycle/concurrency/rollback tests;
- assignment/SLA concurrency and escalation tests;
- promotion idempotency, duplicate prevention, lost-response replay, SiteScore failure/retry tests;
- outbox at-least-once/dedup/replay/DLQ tests;
- SQL/GCS reconciliation and WORM verification;
- restore and rollback drill;
- role-based UAT with screenshots/receipts and no hidden backend assumptions.

## 8. Deployment Configuration

The following environment configurations are required to wire the production GCS object store for snapshot persistence and residency validation:

| Variable | Description | Production Value (Example) |
| --- | --- | --- |
| `ODP_OBJECT_STORE` | Selects backend object store runtime. Must be set to `gcs` in production. Falls back to `in_memory` if unset or credentials are missing. | `gcs` |
| `ODP_RESIDENCY_APPROVED_BUCKETS` | Comma-separated list of approved GCS buckets matching residency rules (e.g. `TW_ONLY` residency). | `taiwan-snapshots,tw-intake-snapshots` |
| `GOOGLE_OAUTH_ACCESS_TOKEN` / `ODP_AUDIT_WORM_GCS_TOKEN` | OAuth token required for WORM GCS API writes. Must be provided by runtime environment/service account. | `<auth-token-material>` |

