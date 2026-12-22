# Fathom webhook testing receiver

`POST /integrations/fathom/webhook` receives Fathom meeting JSON, verifies its
signature, logs the complete payload, and returns `200 {"status":"received"}`.
This is a temporary logging-only integration requested for testing. It does not
create submissions, download media, write to PostgreSQL/B2, queue transcription,
or trigger Clio's outgoing transcript-ready webhooks. No database migration or
new dependency is required.

## Setup

1. In the backend's private `.env`, set `FATHOM_WEBHOOK_SECRET` to the full
   `whsec_...` secret for the Fathom webhook that will call this endpoint. An
   absent or blank secret disables the receiver. Never put it in frontend env
   files or a callback URL.
2. Start/recreate the backend with `docker compose up --build` from `clio-be`.
   Compose injects environment variables when containers are created; restarting
   an existing container alone does not load changed `.env` values. For an
   existing stack, `docker compose up -d --no-deps --force-recreate api` recreates
   just the API with the new configuration. With native Uvicorn, restart the
   process after changing `.env`.
3. Expose the API through your public HTTPS host or a development tunnel to
   local port 8000. In Fathom's **Settings > API Access > Manage**, set this
   webhook's Destination URL to
   `https://YOUR-PUBLIC-HOST/integrations/fathom/webhook` (no trailing slash).
   Fathom cannot call your machine's `localhost` directly.
4. Select the recording triggers and included content in Fathom, then record a
   brief meeting. Fathom sends meeting data when its content is ready. Follow
   `docker compose logs -f api`, or the native Uvicorn console, to see
   `Fathom webhook received webhook_id=... payload=...`.

The Fathom API key is used when **calling Fathom's API**, including registering
webhooks programmatically. This receiver does not call that API and needs only
the webhook secret; do not send an API key or a Clerk token to this endpoint.
These settings are independent of `WEBHOOKS_ENABLED`, `WEBHOOK_TESTING`, and the
outgoing callback-host allowlist.

## Request and response contract

Fathom authenticates with the `webhook-id`, `webhook-timestamp`, and
`webhook-signature` headers. Verification follows Fathom's documented Standard
Webhooks format: HMAC-SHA256 over the original request bytes prefixed by
`{id}.{timestamp}.`, with the Base64-decoded webhook secret. Only `v1` signatures
are accepted; any matching signature in a space-delimited list is sufficient.
The timestamp must be within five minutes in either direction of the API clock.
Clerk authentication does not apply to this server-to-server route. Existing
Clerk-protected APIs retain their authentication requirements.

The body must be a UTF-8 JSON object. All fields, including optional transcript,
summary, action items, and future fields, are retained in the log. Playback/share
links are logged as data; they are not fetched or treated as stored video bytes.
The default body limit is 10 MiB, enforced while reading even when Content-Length
is absent. `FATHOM_WEBHOOK_MAX_BYTES` can change this positive byte limit.

| Status | Meaning |
| --- | --- |
| `200` | Signature and JSON accepted; payload logged; `{"status":"received"}`. |
| `400` | Signed body is invalid UTF-8/JSON or is not an object. |
| `401` | Signature headers are missing/invalid, payload is altered, or timestamp is outside five minutes. |
| `413` | Body exceeds the configured byte limit. |
| `503` | Receiver is disabled because no webhook secret is configured. |

Only accepted payloads are logged. Entries use JSON escaping on one line and
include the webhook ID. Request headers, signing secrets, and API keys are never
included by the receiver. The payload itself may include full transcripts,
participant names/emails, and whatever other content Fathom was configured to
send. Entries inherit Uvicorn's INFO console logging; deployment log retention
applies. Removing the secret and recreating/restarting the API disables intake.

There is no durable receipt or deduplication: retries with the same webhook ID
are accepted and logged again if their signed timestamp is still valid. A `200`
confirms logging only, not recording storage or processing.

## Verification

Run the isolated receiver tests from `clio-be`:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -p test_fathom.py -v
```

They send locally signed requests through the real FastAPI app and check payload
logging, raw UTF-8 bodies, multiple signatures, tampering, timestamp tolerance,
invalid JSON, size limits without Content-Length, disabled configuration, and
absence of storage/processing/Clerk calls. They do not establish live delivery
from Fathom. That requires configuring the private secret and reachable URL,
then receiving an actual meeting event.

Local verification on 2026-12-22: all 12 receiver tests passed. The full native
backend suite reported 73 passed and 36 skipped (Compose/PostgreSQL/Redis and
FFmpeg-dependent scenarios). A separate synthetic HTTP smoke check started
Uvicorn on a temporary loopback port: the signed POST returned `200`, an altered
POST returned `401`, and exactly one full payload appeared with default INFO
console logging. It used isolated test settings and did not contact Fathom,
the configured database, B2, or a processing worker.

Official Fathom documentation checked on 2026-12-22:
[webhook setup and verification](https://developers.fathom.ai/webhooks),
[meeting payload](https://developers.fathom.ai/api-reference/webhook-payloads/new-meeting-content-ready),
and [API webhook registration](https://developers.fathom.ai/api-reference/webhooks/create-a-webhook).
