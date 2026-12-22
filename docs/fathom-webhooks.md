# Fathom meeting ingestion

`POST /integrations/fathom/webhook` verifies Fathom signatures and commits a shared
meeting, an `audio-v1` processing run, and its durable outbox entry before returning
`200`. The worker downloads the original recording through Fathom's official API,
preserves it in the existing private Backblaze bucket, and runs the same FFmpeg /
OpenRouter MAI pipeline used for uploaded recordings. The supplied Fathom transcript
is retained as source metadata; it is not used as Clio's final transcript.

This supersedes the temporary logging-only receiver. The operator verified live
webhook delivery on 2026-12-22 before this change. The new storage/transcription
flow has isolated integration coverage, but has not been verified against a live
Fathom recording. Local Fathom credentials were absent during implementation.

For the API/thread-pool/worker responsibilities, sequence diagram, decision
rationale and recovery model, read the
[Fathom architecture and decisions](fathom-architecture.md). This guide covers
configuration, HTTP contracts and operator procedures.

## Setup and deployment

Keep these backend-only values in the deployment's private environment:

```dotenv
FATHOM_WEBHOOK_SECRET=<the existing webhook signing secret>
FATHOM_API_KEY=<a Fathom personal API key with recording download access>
TRANSCRIPTION_ENABLED=true
TRANSCRIPTION_ADAPTER=app.providers.openrouter_mai
OPENROUTER_API_KEY=<the existing MAI credential>
```

Retain the existing PostgreSQL, private B2 and Redis settings. API and worker need
the same configuration and release. Fathom's key is separate from its signing
secret; only the worker sends `X-Api-Key` to Fathom. Do not put either secret in
frontend settings, callback URLs, logs or source control. Downloads belong to the
API client that requested them; keep its key stable while an import is pending.

No new dependencies, tables or column changes are required. Existing submission,
transcription and outbox tables must already be initialized. For a fresh database,
use the existing `python -m app.uploads` initializer. The new submission statuses
fit the existing string column, and source metadata uses existing JSON fields.

For development, run `docker compose up --build` from `clio-be` to recreate both
API and worker. For production, deploy a fresh release to **both API and worker**
using the project, two Compose files, and instructions in
[the production runbook](deployment.md). An old worker cannot import Fathom runs.
A plain container restart does not load new environment values or release images.
The frontend also needs its updated build for All uploads and import statuses.

The existing Fathom Destination URL remains
`https://YOUR-PUBLIC-HOST/integrations/fathom/webhook`. No webhook recreation is
needed. The secret still authenticates the original request bytes with the
existing five-minute timestamp tolerance. Outgoing `WEBHOOKS_ENABLED`,
`WEBHOOK_TESTING` and callback allowlists do not control Fathom receipt.

## Production release deployments

The commands above select the repository's default development Compose stack.
They do not update a separately deployed production project or release image.
Source changes in a checkout only reach a production image after building and
deploying a new release (or pulling an already-built release), then recreating
the production API using its original project name, Compose files, and production
environment. Set the webhook secret in the environment used by that API.
Recreating a container with the old image does not add the new route. See the
[production deployment runbook](deployment.md) for the actual server's release,
environment-update, verification and rollback commands.

During server troubleshooting on 2026-12-22, the supplied container listing showed
two projects: development `clio-backend-api-1` published on host port 8000, and
production `clio-production-api-1` using `clio-backend:release-001` on host port
8001. Nginx forwarded the public hostname to 8001. A local unsigned POST to the
development API returned 401 while the public route returned 404. Keep Nginx
pointing to the intended production API and deploy the receiver there; changing
the upstream to 8000 would switch public traffic to the development stack.

The production override is server-managed and is not present in this checkout.
For that deployment, inspect only its Compose-file label to find the actual
configuration, without printing container environment secrets:

```bash
docker inspect clio-production-api-1 \
  --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}'
```

Use the discovered production files and `clio-production` project for release
commands. Check the receiver at the production host port and public hostname
after deployment: an unsigned POST should return 401 when the secret is set,
or 503 when it is unset. Only correctly signed, durably accepted meetings return 200.
`docker logs -f clio-production-api-1` follows that API's logs directly.

After deploying the receiver to production, the public unsigned probe returned
401 on 2026-12-22. The operator then confirmed live Fathom delivery was working.
That historical verification covered the logging receiver only; the ingestion flow below still needs a live deployment smoke test.

## Receipt contract and deduplication

The signed UTF-8 JSON object must contain a positive 64-bit integer `recording_id`,
a nonblank `title`, and timezone-aware `recording_start_time` /
`recording_end_time` values in order. All received fields are retained in the
private database payload and, after import, the private B2 `meeting.json`, including
invitees, source links, Fathom transcript, language and nullable fields. The display
title uses the first 200 trimmed characters; the complete original remains in the
source payload. Captured date comes from the recording start time.

The receipt is:

```json
{"status":"received","submission_id":"<uuid>","run_id":"<uuid>"}
```

A receipt confirms a durable queued meeting, not stored media or a Ready transcript.
The existing `(owner, request_key)` unique constraint deduplicates by Fathom recording
ID under `integration:fathom`, including concurrent deliveries and new webhook IDs.
A repeat returns the original IDs and does not replace metadata, enqueue another
run, restart Failed work or repeat completed transcription. Already committed
receipts can be acknowledged if provider configuration is later unavailable.

The first accepted payload wins. `is_test_event` is preserved without special
filtering: signed test payloads with real downloadable recording IDs follow the
same workflow. Synthetic IDs fail visibly if no recording exists. There is no
backfill of old payload logs; resend an authentic event to ingest a previous meeting.

| Status | Meaning |
| --- | --- |
| `200` | Meeting/run/outbox committed, or the recording already has a committed receipt. |
| `400` | Invalid UTF-8/JSON, non-object body or nonstandard JSON constants. |
| `401` | Missing, invalid or expired Fathom signature. |
| `413` | Body exceeds `FATHOM_WEBHOOK_MAX_BYTES` (default 10 MiB). |
| `422` | Required recording metadata is invalid. |
| `503` | Receiver secret, database/B2 configuration, API key, or enabled transcription/adapter is missing, or durable receipt could not commit. |

Only new receipts require enabled transcription and a nonblank Fathom API key.
Configuration checks do not prove external credentials or permissions work; the
worker exposes sanitized failures. Logs now contain receipt/run IDs only, without
meeting text, participant data, API keys or signed media URLs. Historical payload
logs remain subject to the deployment's existing log retention.

## Recording storage and processing

1. Commit an `Importing` video/recording submission owned by `integration:fathom`,
   one Queued `audio-v1` run, and one outbox entry. The source carries Fathom's
   recording ID and the configured B2 bucket. File size is `0` (unknown), with
   `stored=false`; the frontend displays Size pending.
2. The API dispatcher publishes the run ID through Redis. A Celery worker claims
   the run with a PostgreSQL lease and renews it with heartbeats. The worker calls
   `POST /recordings/{id}/download` and persists its
   opaque download ID, then uses `GET /recordings/{id}/downloads/{download_id}`.
   Each claim polls once. Pending generation reschedules after 15 seconds without
   consuming the three failure attempts. Waiting is bounded by
   `FATHOM_DOWNLOAD_WAIT_SECONDS` (default 1800 seconds before recording import).
3. When complete, use the API's signed **file** URL. Webhook playback, meeting and
   share URLs are never fetched. HTTPS, public DNS/IP validation, destination
   pinning, TLS verification, no redirects/proxies, 30-second reads and an overall
   `FATHOM_MEDIA_TIMEOUT_SECONDS` cap (default 1800) protect the transfer. URLs and
   provider response bodies are not persisted or logged. Expired file links cause
   a fresh download request on retry. API timeouts, 408/429/5xx, generation failures
   and transient transfer/storage errors use existing bounded retry/backoff;
   Retry-After is honored up to one day. Invalid credentials/permissions or absent
   media fail visibly.
4. Stream bytes to temporary disk; enforce the exact declared size and the
   existing `VIDEO_MAX_BYTES` limit. Save the original to a claim-specific path
   under `B2_PREFIX/<submission>/<file>/<claim>/recording.<extension>` using B2's
   managed upload. Save the complete original payload beside it as `meeting.json`.
   Video MP4/WebM and audio MP3/M4A/WAV/OGG responses are supported. Audio-only
   recordings retain their actual format; no video is invented.
5. Verify B2's object size and file metadata. Under the active job lease, atomically
   publish the stored key, version/ETag, actual filename/size, source metadata key
   and Saved submission state. Stale workers cannot publish storage references.
   A lost claim can leave unreferenced objects; no new deletion/retention policy
   is introduced.
6. Continue through the existing shared audio extraction, chunked MAI transcription,
   checkpoint assembly and private JSON/TXT artifacts. Final JSON references the
   stored original and Fathom recording ID. The usual lease-protected Ready
   transaction creates outgoing transcript-ready events when enabled. Existing
   Clerk transcript reads and scoped integration read keys work with the same run.

The original becomes downloadable at Saved; transcription may still be Processing
or Failed. A terminal failure before storing the recording sets ImportFailed;
a failure after storing it leaves Saved. Completed original storage and chunk
checkpoints are reused on retry. Original upload expiry cleanup excludes Importing
and ImportFailed; shared imports are not unfinished browser uploads.

## Visibility and operator recovery

Recent uploads now offers **Your uploads** and **All uploads**. Shared meetings are
in All uploads (`/recent-uploads?scope=all&page=1`), with a Fathom source label,
recording ID, real import/processing errors, original downloads and final transcript
view/download. Importing entries refresh every five seconds. Signed-in readers use
the existing all-submissions/read permissions; no recorder email is mapped to Clerk
and no new user account is created. There is no third home-page upload form.

Shared ownership does not grant browser users mutation rights. A signed-in reader
cannot call uploader-only upload/start/retry operations for this owner. An operator
can explicitly retry a Failed import or transcription from the backend directory:

```powershell
.\venv\Scripts\python.exe -m app.fathom_ingestion retry 215254118
```

For the recorded production deployment:

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml exec -T worker python -m app.fathom_ingestion retry 215254118
```

The command prints the existing run ID. It only resets Failed work, clears its
error/download-generation deadline and reuses any stored recording/chunks. It is
safe to repeat while work is already Queued/Processing/Ready. The normal API
outbox recovery dispatches the queued run; Redis/worker/API must be running and
transcription enabled. Fix the reported credentials, permissions, size, provider
or media issue before retrying.

## Verification

Local verification on 2026-12-22: 92 backend tests passed, with 37 skipped
(disposable PostgreSQL/Redis and native FFmpeg-dependent cases); 30 frontend
tests, lint and production build passed. The existing main-bundle size warning
remains.

Run the backend unittest suite plus frontend `npm test`, `npm run lint` and
`npm run build`. Isolated tests cover signed receipt/commit failures, per-recording
deduplication, shared visibility/permissions, pending and expired generation,
storage-before-transcription, MAI output replacing Fathom transcript text, audio-only
media, stale leases, retry reuse, Ready event creation, public pinned downloads,
size/truncation failures, and sanitized API errors. A concurrency test is opt-in
for the disposable PostgreSQL database via `compose.test.yaml`; native SQLite
tests do not verify PostgreSQL locking or a real Redis worker process.

Live release verification still requires a downloadable Fathom recording and valid
backend Fathom credentials: deliver a real signed event, observe Importing -> Saved
and Queued/Processing -> Ready in All uploads, download the original and JSON/TXT,
then resend the event and confirm the same IDs and no new MAI run. Check both
API and worker release tags. A health check or unsigned 401 probe alone cannot
establish recording access, B2 storage or MAI success. MoM/Drive/Slack remain later
stages.

Official Fathom documentation verified on 2026-12-22:
[webhook verification](https://developers.fathom.ai/webhooks),
[meeting payload](https://developers.fathom.ai/api-reference/webhook-payloads/new-meeting-content-ready),
[request a download](https://developers.fathom.ai/api-reference/recordings/request-a-download),
and [download status](https://developers.fathom.ai/api-reference/recordings/get-download-status).
