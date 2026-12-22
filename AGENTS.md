# Clio backend guidance

Fathom ingestion update (2026-12-22): signed receipt commits a shared
`integration:fathom` submission and audio-v1 run/outbox, unique per recording ID.
The worker requests/downloads the original via Fathom's API, preserves it and
meeting JSON in B2, then runs the shared MAI pipeline. Importing/ImportFailed are
submission states; Saved still means stored original, Ready means final transcript.
Requires FATHOM_WEBHOOK_SECRET/FATHOM_API_KEY and enabled configured transcription;
deploy API and worker together. Shared reads appear in frontend All uploads;
Failed retries use `python -m app.fathom_ingestion retry <recording_id>`.
See `docs/fathom-webhooks.md`. Live delivery of the earlier logging receiver was
confirmed; the new ingestion flow is tested in isolation, not live-verified.

Production deployment operations (2026-12-22): see `docs/deployment.md` for the
operator-supplied server layout and commands. Project `clio-production` uses both
Compose files and a tagged release image; Nginx forwards to host port 8001.
Default Compose commands select the separate development stack on port 8000.

Integration read update (2026-12-16): `/integrations/transcripts/{transcript_id}`
and `/access` support subscription-scoped hashed API keys. Owner-controlled keys
read only assigned Ready transcripts, independently of dispatch enablement.
Initializer adds clio_transcript_read_keys. See `docs/integration-transcripts.md`.

Callback readiness update (2026-12-16): registration/reactivation no longer resolve
DNS or contact receivers. URL/allowlist and prohibited-literal-IP checks remain;
public DNS validation and IP pinning run on every delivery. Missing DNS is retryable
and exposed as a sanitized delivery error. See `docs/webhooks.md`.

Webhook integration update (2026-12-16): owner-managed Clerk-authenticated
`/webhooks/subscriptions` APIs and durable app-wide `clio.transcript.ready.v1`
broadcasts are implemented, disabled by default. Final Ready commits the event and
per-subscriber deliveries atomically; the API dispatches signed HTTPS callbacks
independently of Celery. See `docs/webhooks.md` for activation, hostname allowlist,
encryption key and delivery/retry contracts. No Zeto/Drive/MoM code is included.

For shared product context and work across both apps, read
[the workspace guidance](../AGENTS.md) once per task when available, then follow
the backend-specific instructions below. Paths in that guide are relative to
the parent `clio` directory. If the parent guide or sibling frontend is unavailable,
request the missing context/access when the task requires it.

Read this file before backend work. Inspect the existing implementation and read
`docs/architecture-decisions.md` if it exists. Preserve existing instructions and
work. Implement application features only when requested.

## Confirmed requirements

### Purpose and immediate MVP

- Clio is an internal application that collects documents and meeting recordings
  and eventually generates minutes of meeting (MoM), decisions, action items, and
  references to original media.
- The backend uses Python and FastAPI. The frontend uses React. Users are
  internal only, Clerk is the confirmed authentication provider, and access is
  invite-only using Clerk's Invite-only access mode. Selected endpoints/routers
  use the `require_auth` dependency with Clerk Bearer session tokens; `/health`
  stays public. See `docs/authentication.md`. Sign-in methods and resource
  authorization remain open; see ADR 01 in
  `docs/architecture-decisions.md`.
- The immediate MVP receives files and recording information through API entry
  points. Parsing, transcription, AI generation, Google Drive delivery, and Slack
  publishing belong to later stages. Design ingestion so later stages reuse intake
  logic. Never describe a submission as parsed or processed merely because it was
  received.

### Three logical entry points

- Document ingestion: receive multiple documents and their submission metadata.
- Video ingestion: receive an uploaded recording.
- Fathom ingestion: receive recording information from Fathom and integrate it
  into the recording workflow.

Endpoint paths, HTTP methods, and request/response contracts are undecided.
Uploaded videos and Fathom recordings must eventually use the same recording
processing engine. Keep source-specific intake separate from shared processing.

### Document submissions

- A submission has a required title, optional brief description, optional date
  captured, and multiple attached files.
- Files submitted together belong to one submission and contribute to one combined
  generated result.
- The frontend will allow successive file additions, keeping each filename visible
  while making the upload control available again. The backend must support this
  grouped submission concept without assuming an upload protocol.

### Recordings and Fathom

- Audio is the priority for generating meeting minutes. This does not settle
  whether visual analysis will be included.
- Preserve raw/original video in an object-storage bucket using S3 or an alternative
  provider. Generated MoM must reference that stored recording; the provider and
  link format are undecided.
- Do not automatically apply document metadata fields or attachment requirements
  to video submissions.
- Before implementing Fathom integration, verify its current official API and
  webhook documentation. Distinguish recording metadata, transcripts, playback
  links, downloadable media, and actual received video bytes.
- Do not assume a playback/share URL is a downloadable video file. Receiving a
  Fathom event does not mean the original video has been stored: obtain and save
  the media before making that claim.

### Eventual generation and delivery

The eventual workflow extracts document content, obtains transcripts from recording
audio, generates MoM/decisions/action items, and includes references to original
recordings. It saves generated documents to a Google Drive folder selected by AI
and shares meeting minutes and action items in Slack. Automatic publishing versus
review/editing before publishing remains undecided.

## Current frontend integration

Compose update (2026-12-16): preferred backend startup is `docker compose up --build`.
Redis dispatches Celery jobs; PostgreSQL remains authoritative for recovery and
checkpoints. Local transcription is enabled for upcoming Saved transitions;
existing dummy submissions are excluded from automatic processing. See
docs/docker.md. Prior standalone polling-worker instructions are superseded.

Upload integration update (2026-12-15): document/video forms consume the existing
submission endpoints in `app/uploads.py`, with direct signed multipart uploads
to B2 and backend-confirmed Saved receipts. PostgreSQL metadata and the existing
`clio-bucket` are the current implementation, rather than new provider selections.
See `docs/uploads.md` for schema setup, pooler settings, bucket CORS, and 503
diagnostics. The earlier open-contract notes predate this implementation.

`GET /auth/me` returns a validated `CurrentUserResponse` containing `user_id`;
`/health` remains public. CORS allows exact configured origins, GET/POST, and
Authorization/Content-Type/Idempotency-Key headers, with unauthenticated OPTIONS preflight and
cookie credentials disabled. `CORS_ALLOWED_ORIGINS` optionally supplies a separate
JSON origin list; otherwise CORS uses `CLERK_AUTHORIZED_PARTIES`. These remain
separate checks. The local frontend runs at `http://127.0.0.1:5173` with a strict
port. The local environment and example also explicitly allow
`http://localhost:5173` for CORS and Clerk token origins. See
`docs/authentication.md`; extend the method/header policy when adding
operations that need it. Application construction is import-safe; settings load
when the middleware stack starts and are validated during startup.

## Implementation recommendations

These are development recommendations, not approved technology selections.

- Keep clear boundaries between API routes, validation, ingestion services,
  storage, persistence, and future processing. Avoid duplicating intake logic.
- Preserve original files, avoid loading entire large recordings into memory, and
  use configurable infrastructure settings.
- When implementation is requested, verify meaningful behavior: grouped
  submissions, metadata validation, stored-file integrity, and failure handling.
- Maintain `docs/architecture-decisions.md` as the running decision record. Read
  it when present; create/update it as architectural decisions are made. Record
  explicit user choices and clearly label assumptions and proposals. Do not turn
  suggestions or existing dependencies into user-approved architectural choices.

## Unresolved decisions

OpenRouter adapter update (2026-12-16): `app.providers.openrouter_mai` is implemented;
FFmpeg/ffprobe are installed. Real short synthetic English transcription passed.
Processing remains disabled pending representative Filipino/mixed-language quality
and authenticated browser checks. See `docs/transcription.md` and `.env.example`.

Processing foundation update (2026-12-16): the approved transcription plan now
has PostgreSQL durable runs, a separate local worker, chunk checkpoints, and
private transcript artifacts. MAI provider adapter verification and FFmpeg setup
remain prerequisites; automatic transcription is disabled. See
`docs/transcription.md` for current decisions, contracts and verification limits.

Keep these open until explicitly resolved and recorded:

- Database and ORM; Python dependency/environment tooling; hosting and deployment.
- S3 or alternative storage provider; recording-link format; recording access
  permissions and retention.
- Clerk sign-in methods, MFA, session duration, invitation administration, and
  resource authorization. API authentication uses explicit dependencies and
  expiry-based token verification with five seconds of clock tolerance.
- Uploading through FastAPI versus directly to object storage; individual document
  uploads before final submission versus a combined multipart request.
- Processing workers, queues, and retry mechanisms.
- Parsing, transcription, and AI providers; inclusion of visual analysis.
- Supported document formats, file-count/size limits, and scanned-document handling.
- Video-form metadata, attachment count, typical duration, and maximum file size.
- API paths, methods, schemas, status model, and error contracts.
- Fathom trigger/media/transcript choices are resolved by the 2026-12-22 ingestion
  update: signed ready webhook, official download API, preserve original and run
  MAI again; shared integration ownership. See the Fathom guide for remaining live
  verification and supported formats.
- Automatic publishing versus review/editing before publishing.

Do not select PostgreSQL, SQLite, Redis, Celery, or other technologies and describe
them as user-approved decisions. Existing `requirements.txt` and local environment
files describe the current repository, not a confirmed long-term tooling choice.
