# Clio architecture decision record

## Fathom recording ingestion and shared ownership (2026-12-22)

- **Status:** Accepted through the user's feature request and explicit choices:
  run MAI on the recording again, preserve the original in B2, and use a shared
  Fathom integration visible in All uploads. Supersedes the logging-only receiver.
- **Contract:** Keep the signed webhook route and five-minute verification. Commit
  one `integration:fathom` submission, audio-v1 run and outbox entry per recording
  ID before 200; the existing owner/request-key constraint deduplicates concurrent
  and repeated events. The first payload is retained without replacing metadata
  or resetting Failed work on duplicates. No new tables/dependencies are needed.
- **Execution and rationale:** Receipt persistence runs in FastAPI's thread pool;
  its background dispatcher publishes run IDs through Redis. A separate Celery
  worker owns recording downloads, B2 import, FFmpeg and MAI orchestration. This
  keeps long media operations outside the webhook response and reuses existing
  PostgreSQL leases/checkpoints/recovery. Pending Fathom generation reschedules
  the job and releases the worker slot.
- **Implementation choices:** Fathom's documented download request/status API
  supplies a real file URL. Poll through existing job leases/recovery; stream and
  bound media, pin public HTTPS destinations, save claim-specific original/JSON
  objects, then atomically publish Saved plus source version/ETag under the lease.
  Continue through the existing MAI worker, transcript artifacts and Ready event
  transaction. The Fathom transcript remains source metadata only.
- **Tradeoffs:** One recording task per configured worker, with at most two MAI
  chunk requests at once. Reusing the stored-source pipeline adds a B2 download
  after importing the original. External requests execute at least once, so an
  uncertain response can repeat a provider call; lost claims may leave orphaned
  objects. See [execution architecture](fathom-architecture.md) for the sequence,
  ownership boundaries, decision rationale and recovery guarantees.
- **Ownership/operations:** Existing authenticated all-submission reads expose
  shared imports; browser mutation stays uploader-only. Failed shared work has an
  operator CLI retry, preserving stored originals/chunks. Importing/ImportFailed
  are additive string states; file size zero means unknown only before import.
  API/worker need the Fathom key and the same new release. No past log backfill.
- **Verification limits:** Signed intake, mocked API/B2/MAI worker flow, failures,
  recovery, final reads/events and frontend contract checks are covered locally.
  Real Fathom download, storage and representative transcription still need a live
  smoke test; earlier live delivery only established the old receiver. See
  [Fathom setup](fathom-webhooks.md) for configuration and official API references.

## Production deployment operations recorded (2026-12-22)

Operational observations from the user's server output/configuration: production
is Compose project `clio-production`, using `compose.yaml` plus a server-managed
`compose.production.yaml`, with `CLIO_RELEASE` image tags and host port 8001.
Host Nginx forwards `clio-api.ourwebtesting.xyz` to that production port. A
separate development project uses port 8000 and a mounted source tree. These
are recorded deployment facts, not new infrastructure selections made by this
documentation task. See [deployment runbook](deployment.md) for release,
environment-update, verification and rollback procedures. The user requested
the runbook after confirming working Fathom delivery.

## Fathom webhook logging receiver (2026-12-22)

- **Status:** Superseded by Fathom recording ingestion above. Accepted for temporary
  testing; the operator confirmed working live
  Fathom delivery on 2026-12-22 after updating the production image.
- **Source:** User requested a backend webhook to receive and log Fathom data,
  with no further action, and stated that they have its webhook secret/API key.
- **Decision:** Add `POST /integrations/fathom/webhook`, authenticated using
  Fathom's documented Standard Webhooks signature and five-minute timestamp
  tolerance. A missing/blank `FATHOM_WEBHOOK_SECRET` disables receipt. Accepted
  JSON objects are logged in full and acknowledged with `200`; no persistence,
  downloads, or processing is started. API keys are not needed by the receiver.
- **Implementation details:** Existing Python cryptographic primitives implement
  the documented verification format without dependencies or schema changes.
  The configurable body cap defaults to 10 MiB. Repeated deliveries log again;
  there is no durable deduplication in this temporary receiver. The frontend and
  outgoing Clio webhooks are independent of this entry point.
- **Follow-up:** Ingestion/media/processing choices were resolved by the recording
  ingestion entry above. See [current setup](fathom-webhooks.md).

## Scoped integration transcript retrieval (2026-12-16)

Accepted through the user's approved retrieval plan and implementation request:
dedicated per-subscription read-only API keys, independent from signing secrets and
Clerk sessions, authorize only persisted event assignments. Serve stored final JSON
and 300-second JSON/TXT signed links by run UUID. Store key hashes; show plaintext
once. Rotation/revocation and subscription disabling invalidate keys; reactivation
requires a new key. Reads work independently of global delivery activation. One
additive credential table; no new environment secrets, original access or Zeto code.
See `integration-transcripts.md` for API and issued-link revocation limits.

## Register future callback hostnames (2026-12-16)

Accepted by the user's registration-before-DNS plan and implementation request:
creation/reactivation validate URL syntax and the allowlist, without DNS or HTTP.
Prohibited IP literals remain rejected. Every outbound attempt still resolves DNS,
rejects prohibited addresses, pins the validated IP and verifies TLS. Missing DNS,
no address records and timeouts are retryable under the existing attempt limit,
with a sanitized DNS error visible in delivery history. No schema change; activation,
ownership, signing and secret handling remain unchanged. This supersedes the earlier
requirement to resolve DNS during registration. See `webhooks.md`.

## Webhook management UI support (2026-12-16)

Accepted as part of the approved UI plan: authenticated `/webhooks/options` can be
read while disabled and exposes only enabled/event_types/allowed_hosts. Paginated
subscription/delivery responses add has_more; delivery entries include their event
envelope. DELETE is permitted in exact-origin CORS. Ownership, encryption, delivery
and activation semantics are unchanged. These are additive API changes with no
schema migration. Existing uncommitted webhook work is preserved. See `webhooks.md`.

## Transcript-ready webhook registration (2026-12-16)

- Status: Accepted; implementation ships disabled pending configuration and real
  invited-user callback verification.
- Source: user approved the revised Clio-only webhook plan and requested implementation.
- Decision: signed-in users register/manage only their own app-wide subscriptions;
  notify all matching active subscribers using signed JSON POST after final Ready.
  Use processing run IDs as transcript IDs. One durable event and recipient snapshot
  commit with Ready under the worker lease; independent deliveries use PostgreSQL
  leases, bounded HTTP, retries and owner-requested replay with stable event IDs.
- Security: exact callback-host allowlist, public-IP validation on every request,
  pinned network destination with verified TLS hostname, no redirects/proxies,
  per-subscription Standard Webhooks signing secrets encrypted with a backend
  Fernet key. Subscription ownership does not filter events by uploader.
- Scope: registration/delivery API only; no frontend management UI, Zeto receiver,
  machine transcript retrieval, Drive filing or MoM generation. Older discussion
  of a Zeto receiver is superseded for this implementation.
- Operations: additive tables, disabled default, no historical backfill, preserved
  encryption key and failure inspection through owner-scoped APIs. See
  [webhook setup and contract](webhooks.md).

## Purpose and status

Use this file as the running source of architectural decisions alongside
[AGENTS.md](../AGENTS.md). The
[decision checklist](architecture-decision-checklist.md) defines the discussion
order and open topics. Its numbering is used below for traceability.

Clerk has been selected for authentication, with invite-only access limited to
internal users. ADR 01 records these accepted choices and remaining open questions. Other
architectural selections remain open unless explicitly recorded below.

## Confirmed baseline

These requirements come from the user's project brief and subsequent explicit
choices, not proposals:

- Clio is an internal application with a planned React frontend requiring
  authentication and a Python/FastAPI backend. Users are internal only, and Clerk
  is the selected authentication provider, with invite-only admission.
- The ingestion MVP has three logical entry points: grouped documents, uploaded
  recordings, and Fathom recording information. Exact API contracts remain open.
- A document submission has a required title, optional brief description and date
  captured, and multiple files contributing to one combined generated result.
  Video metadata and attachment requirements must be decided separately.
- Uploaded and Fathom recordings eventually use the same processing engine, with
  source-specific intake separated. Audio has priority; visual analysis is open.
- Preserve originals; original video belongs in object storage and generated MoM
  must reference it. The storage provider and link/access design remain open.
- Successful receipt must not be presented as successful parsing or processing.
  A Fathom event or playback URL does not establish that original video was stored.
- Extraction, transcription, AI generation, Google Drive delivery to an AI-selected
  folder, and Slack publishing are later stages. Publishing review is undecided.

## Repository observations

At inspection on 2026-12-15, the repository contained a minimal FastAPI application
with a `/health` endpoint, `requirements.txt`, and a local virtual environment.
These observations do not select permanent tooling or settle any open design.

## Decision index

| Checklist topic | Status | Decision |
| --- | --- | --- |
| 01 - User authentication | Partial | Clerk, invite-only admission, explicit route/router protection, and expiry-based verification selected and implemented. Sign-in methods and administration remain open. |
| 02-13 - Remaining ingestion MVP decisions | Open | See checklist; no selections approved. |
| 14-15 - Fathom integration | Accepted | Signed durable intake, official media download, B2 preservation, MAI transcription and shared ownership implemented; live ingestion verification pending. |
| 16-22 - Processing and delivery | Open / later stage | Deferred from ingestion implementation. |

Split grouped index rows into individual entries as topics are discussed. Use
**Proposed** for recommendations awaiting a choice, **Partial** when some choices
remain open, **Accepted** for explicit user decisions, and **Superseded** when an
accepted choice is replaced. Keep the reason and replacement reference for history.

## ADR 01 - Internal authentication with Clerk

- **Status:** Partial. Audience, provider, invite-only admission, explicit route
  protection, and expiry-based verification accepted. API authentication is
  implemented; sign-in and administration choices remain open.
- **Date:** 2026-12-15.
- **Context:** Clio is for internal users and needs authentication across the
  planned React frontend and FastAPI backend.
- **Decision:** Use Clerk for authentication with its Invite-only access mode.
  Invite internal users only; public self-service signup is not allowed.
  Selected endpoints and routers require Clerk Bearer session authentication via
  a shared FastAPI dependency. User chose standard verification: revoked sessions'
  existing tokens remain usable until expiry. Implementation retains the SDK's
  five-second clock tolerance.
- **Rationale:** Explicit user preference. No provider comparison or cost/feature
  approval is implied.
- **Consequences:** Operators must configure Clerk's Invite-only access mode.
  Backend verification and frontend Clerk sign-in integration are implemented;
  enabled sign-in methods and invitation management still need to be defined.
  Choosing Clerk alone does not define permission to read or modify submissions;
  authorization and ownership remain ADR 02.
- **Options considered:** Clerk selected directly by the user. Invite-only access
  was selected after discussing invitations versus company-email-domain admission.
  Invitations alone do not restrict an application configured for Open access;
  configure the Invite-only access mode when implementation is requested.
- **Open questions:**
  - Which sign-in methods are enabled, and is MFA required?
  - Who manages invitations, and through which administrative workflow?
  - What overall session lifetime should be configured in Clerk?
- **Evidence:** User: "The users will just be internals. I want to use clerk for
  the authentication part." Then: "Sure, invite-only" in response to the
  invitation-only versus company-domain admission choice.
  User then selected explicit protection of selected endpoints/routers and
  expiry-based verification, and requested implementation of the authentication
  plan. See [API authentication](authentication.md) for setup, environment
  configuration, testing, and dependency usage. Local tests use generated signing
  keys; real smoke testing requires an invited Clerk development account.
- **Integration implementation (2026-12-15):** User requested the CORS fix and
  frontend/backend Clerk login plus `/auth/me` integration. Exact-origin CORS now
  permits GET and Authorization/Content-Type headers without cookie credentials.
  It defaults to the validated `CLERK_AUTHORIZED_PARTIES` list, with an optional
  independent `CORS_ALLOWED_ORIGINS` override. The frontend pins its local origin
  to `http://127.0.0.1:5173`. `/auth/me` publishes `CurrentUserResponse` with a
  required `user_id` string, validated by the frontend. Isolated tests, live
  preflight/401 checks, and browser sign-in rendering passed; a real invited-user
  authenticated request remains to be verified. These are implementation choices
  for the requested integration, not selections of production origins or roles.
- **Local-origin follow-up (2026-12-15):** The user reported preflight 400s while
  running both apps with the parent `npm run dev`. The running API accepted
  `127.0.0.1:5173` and rejected `localhost:5173` as an unlisted origin. The local
  environment and example now list both addresses for CORS and Clerk token
  validation. Both pass live preflight and an isolated signed-token regression;
  untrusted origins remain rejected. No production-origin policy changed.
- **Official documentation checked on 2026-12-15:**
  [Restricting access](https://clerk.com/docs/guides/secure/restricting-access) and
  [Inviting users](https://clerk.com/docs/guides/users/inviting).
  Clerk documents Invite-only mode and domain allowlisting as different admission
  mechanisms. Invite-only admission does not select a sign-in method; actual
  Clerk Dashboard configuration has not been performed by this implementation.

## Upload infrastructure repair (2026-12-15)

Source: user-approved fix plan for upload 503 responses. Read-only diagnosis
confirmed an unsupported `pgbouncer=true` database option, a missing submission
table, configuration targeting nonexistent bucket `clio` instead of the existing
`clio-bucket`, and no S3 bucket CORS rule. The local configuration is corrected,
psycopg automatic prepared statements are disabled for the existing Supabase
transaction pooler, the additive schema setup is applied, and a PUT/Content-Type
CORS rule permits the two existing local frontend origins. Other access rules
and infrastructure selections are unchanged. Sanitized infrastructure logging
preserves the existing HTTP response contract. See `uploads.md` for setup and
verification; live Clerk browser authentication remains a separate smoke check.

## Decision entry template

## Recording processing foundation (2026-12-16)

Compose/Celery follow-up: user explicitly selected a Redis-backed worker with
PostgreSQL recovery, and automatic processing of upcoming uploads only. FastAPI
now publishes run IDs from a durable outbox; Celery consumes them using specific
run claims and existing leases/checkpoints. Recovery stays in the API dispatch
loop. Existing Saved submissions are never automatically backfilled. Compose
starts Redis/API/worker after an additive initializer. See docs/docker.md.
Celery requires python-dateutil 2.9.0.post0, replacing the previously installed
unlisted 4.0.0; dependency pins record this compatibility constraint.

OpenRouter implementation follow-up: the supplied coworker sample establishes
OpenRouter's transcription endpoint and `microsoft/mai-transcribe-2.5`. The adapter
now supports English/Filipino autodetection, clean/verbatim, optional vocabulary,
timed segments/words and speaker labels. New chunk default is 300 seconds. Real
synthetic English provider smoke and real FFmpeg chunk extraction passed. Processing
remains disabled pending representative recordings and authenticated browser checks.
No database migration was needed for this adapter.

User approved the phase-one plan: automatic transcription after Saved, separate
local Python worker, long-recording chunking, timestamps and chunk-scoped speakers,
Recent Uploads controls, all-authenticated transcript reads and uploader-only
start/retry. Older Saved videos are opt-in. PostgreSQL durable runs, leases and
private B2 transcript artifacts are implemented. MAI provider adapter specification
is explicitly deferred until the coworker's endpoint and sample request are known.
Automatic processing remains disabled. See [transcription](transcription.md) for
setup, architecture, API contract and verification limits. MoM/Drive remain later.

For each discussed topic, add an entry with these fields:

- **Checklist ID and title:**
- **Status:** Open / Proposed / Partial / Accepted / Superseded.
- **Date:** Date of discussion or acceptance.
- **Context and constraints:** Relevant user needs and verified technical facts.
- **Options considered:** Meaningful alternatives and tradeoffs.
- **Decision:** Explicit user choice; leave unresolved parts clearly open.
- **Rationale:** Why the choice fits the requirements.
- **Consequences:** Effects on API contracts, data, operations, cost, and dependencies
  where relevant.
- **Assumptions/proposals:** Label each explicitly; do not imply approval.
- **Open questions and follow-up:** Remaining work and related checklist topics.
- **Evidence:** User confirmation and supporting documentation links/dates when used.

Update the index when an entry changes status. Update `AGENTS.md` when an accepted
choice resolves an item listed there as open; do not overwrite unrelated guidance.

## Local webhook testing (2026-12-17)

User approved the WEBHOOK_TESTING plan. Implemented an off-by-default backend
flag permitting exact-allowlisted loopback and Docker-host callbacks with HTTP
and custom ports. Public callbacks retain existing DNS/pinning/TLS rules.
Options expose the flag to frontend validation; every delivery rechecks current
policy. No schema changes or synthetic-event endpoint. See webhook guides.
