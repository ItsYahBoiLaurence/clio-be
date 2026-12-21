# Transcript-ready webhook subscriptions

The frontend now provides a protected Webhooks page for owner-managed registration,
disable/reactivate, one-time secrets and delivery history/retry. See the
[interface guide](../../clio-fe/docs/webhooks.md). Authenticated GET `/webhooks/options`
returns `{enabled,event_types,allowed_hosts}` even while disabled; it does not return
keys or secrets. List responses also include `has_more`; delivery entries include
the original `event` envelope. CORS permits DELETE for browser disabling. Activation
and hostname configuration remain backend-only operations.

Clio broadcasts `clio.transcript.ready.v1` after both final transcript artifacts
are stored and the worker commits Ready. Subscriptions are app-wide: they receive
matching events for recordings uploaded by any user. Only their creator can list,
disable, inspect deliveries, or retry them. This uses existing Clerk session
Bearer authentication, not an integration API key.
Zeto/Hermes, Drive, MoM generation, Slack and machine transcript-read APIs are not
part of this change. Existing transcript reads still require Clerk authentication.

## Setup

The feature ships disabled. Apply `python -m app.uploads` (the Compose initializer
does this) to create three additive tables: clio_webhook_subscriptions,
clio_webhook_events, and clio_webhook_deliveries. Existing records are preserved.
Generate a Fernet encryption key privately:

```powershell
.\venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Store the output as backend-only `WEBHOOK_ENCRYPTION_KEY`, and configure:

```dotenv
WEBHOOKS_ENABLED=true
WEBHOOK_ALLOWED_HOSTS=["receiver.example.com"]
WEBHOOK_TIMEOUT_SECONDS=10
WEBHOOK_MAX_ATTEMPTS=5
```

Use the same configuration/key for API and transcription workers. Recreate
containers after environment changes. Preserve the key with database backups;
changing it without re-encrypting stored secrets prevents existing subscriptions
from delivering. Secrets are encrypted at rest and never returned by list APIs.

Callback hosts must exactly match the lowercase allowlist. HTTPS port 443 is
required. Credentials in URLs, fragments, private/loopback/link-local/reserved and
multicast IP literals are rejected during registration. Registration/reactivation
checks URL syntax and the allowlist without DNS or HTTP requests, so a future
callback can be saved before its DNS record or receiver exists. DNS is checked
at every delivery attempt, with a bounded resolver lifetime. Missing records,
no address records, and DNS timeouts are retryable and shown as
"Callback hostname could not be resolved" in delivery history. DNS resolving to
private or other prohibited addresses is rejected before HTTP. Saving a
subscription does not verify receiver availability. Requests connect to a vetted IP while
retaining TLS hostname verification/SNI. Redirects and environment proxies are not
used. An overall request deadline covers DNS, connection and response headers.
Keep URLs free of credentials; receiver authentication uses webhook signatures.

## Registration API

All endpoints require `Authorization: Bearer <Clerk session token>`.

| Request | Result |
| --- | --- |
| POST `/webhooks/subscriptions` | 201 subscription and one-time `signing_secret`; 200 for an existing active registration |
| GET `/webhooks/subscriptions?offset=0&limit=25` | `{items}` for the current user, including inactive registrations |
| DELETE `/webhooks/subscriptions/{id}` | 204; disable and cancel Pending/Sending deliveries |
| GET `/webhooks/subscriptions/{id}/deliveries?offset=0&limit=25` | `{items}` containing IDs, status, attempts, next availability, HTTP status and sanitized error |
| POST `/webhooks/subscriptions/{id}/deliveries/{delivery_id}/retry` | 202; requeue a Failed delivery with its original event ID |

Pagination limit is 1–100. Unknown/non-owned resources return 404. Disabled
feature returns 503; invalid event/URL returns 422; retrying a non-Failed delivery
or an inactive subscription returns 409. Missing/rejected authentication is 401.

Register with JSON:

```json
{
  "event_type": "clio.transcript.ready.v1",
  "callback_url": "https://receiver.example.com/webhooks/clio"
}
```

Only this event type is supported initially. Save the `signing_secret` from the
creation response securely on the receiver. Duplicate active registrations are
idempotent by creator/event/URL and do not reveal the secret again. If the response
or secret was lost, disable and re-register the same URL: it reactivates the same
subscription with a new secret. Cancelled old deliveries stay cancelled. Other
users registering the same URL create separate subscriptions and deliveries.

## Event and receiver verification

Clio POSTs JSON with `event_id`, `event_type`, `occurred_at` (UTC), and `data`:

```json
{
  "event_id": "<event UUID>",
  "event_type": "clio.transcript.ready.v1",
  "occurred_at": "2026-12-16T00:00:00+00:00",
  "data": {
    "transcript_id": "<processing run UUID>",
    "file_id": "<original recording file UUID>",
    "submission_id": "<submission UUID>"
  }
}
```

IDs identify application records, not bucket keys or permission to download.
No transcript contents, credentials or signed object URLs are broadcast.
The request follows [Standard Webhooks](https://www.standardwebhooks.com/):
`webhook-id`, `webhook-timestamp`, `webhook-signature` (`v1,<base64 signature>`).
Verify the **raw request bytes**, before parsing or acting on the event:

```python
import base64, hashlib, hmac, time

def verify(secret, headers, raw_body):
    timestamp = headers['webhook-timestamp']
    if abs(time.time() - int(timestamp)) > 300:
        raise ValueError('Expired delivery')
    key = base64.b64decode(secret.removeprefix('whsec_'), validate=True)
    message = (headers['webhook-id'] + '.' + timestamp + '.').encode() + raw_body
    expected = base64.b64encode(hmac.digest(key, message, hashlib.sha256)).decode()
    if not any(hmac.compare_digest(part, 'v1,' + expected)
               for part in headers['webhook-signature'].split()):
        raise ValueError('Invalid signature')
```

After verification, confirm body `event_id` matches the signed `webhook-id` and
check the event type. Persist/deduplicate by event ID, acknowledge with 2xx quickly,
and do expensive processing separately. Retries keep the same body/event ID and
use a fresh timestamp/signature. Notification acceptance is not downstream success.

## Durability and operations

Ready, the unique event and all matching active-subscription delivery records
commit in the same lease-fenced PostgreSQL transaction. Failed artifact writes,
transaction rollback and stale workers cannot publish completion events. There is
no backfill: only future Ready transitions while enabled generate events; new
subscriptions do not receive earlier events, even if dispatch is delayed.

The API runs an independent five-second dispatcher; a running API is needed for
delivery/recovery. Up to five deliveries run concurrently, each with a 120-second
database lease and random ownership token. HTTP is outside database transactions.
Expired Sending deliveries are reclaimed after restart, up to the attempt limit.
Stale senders cannot update reclaimed or cancelled records. An HTTP request already
in progress at disable time may still reach the receiver.

2xx is Delivered; network errors, 408, 429 and 5xx retry. Other statuses (including
redirects) are Failed. Retries start at 30 seconds, double to a one-hour cap, and add
jitter. Retry-After integer/date is honored up to 24 hours. Five attempts is the
default; interruption after sending can result in duplicate delivery. Each callback
has independent state. Failures never reset transcription status or rerun it.

Use the owner-scoped delivery API to inspect Failed counts/attempts/HTTP status
and retry Failed work. Pending available_at and Sending lease_until expose backlog
and recovery timing in the database. No receiver response bodies or decrypted
secrets are stored/logged. Events/deliveries are retained; no deletion policy is
introduced. To stop delivery, set WEBHOOKS_ENABLED=false in API/worker environments.

## Verification

Run the backend unittest suite. `tests/test_webhooks.py` covers ownership, encrypted
secrets, fan-out, no backfill, completion rollback, stale writers, retries,
cancellation, signing, destination validation and transport pinning. The isolated
Compose test stack also runs the scenarios against disposable PostgreSQL and tests
concurrent delivery claims. Production activation still needs real invited-user
registration and delivery to the intended HTTPS callback; no Zeto is deployed here.

Verified on 2026-12-16: all 73 test executions in the isolated Docker stack passed
(inherited scenarios run against both SQLite and PostgreSQL, so these are not 73
distinct scenarios). This includes a real loopback HTTPS receiver with a temporary
test certificate, signature verification, concurrent registrations and seven-way
fan-out. The test simulates public routing locally and uses an authentication
override; it does not establish live Clerk sign-in or external callback delivery.

## Local webhook testing

Set backend `WEBHOOK_TESTING=on` to permit allowlisted localhost, loopback IP
literals and `host.docker.internal` callbacks over HTTP/HTTPS with custom ports.
The default is `off`; `true`/`false` are also accepted. Public callbacks retain
HTTPS port 443, public DNS validation and IP pinning in either mode. Local HTTPS
still verifies certificates. No migration is required. Registration still performs
no DNS lookup or receiver request; every delivery uses the current policy.

Example backend `.env` additions (preserve your existing encryption key):

```dotenv
WEBHOOKS_ENABLED=true
WEBHOOK_TESTING=on
WEBHOOK_ALLOWED_HOSTS=["localhost","127.0.0.1","host.docker.internal"]
```

Recreate containers from `clio-be` with `docker compose up -d --build` so API and
worker load the settings. `WEBHOOK_TESTING` does not itself enable webhooks or
remove the encryption-key/allowlist requirements. For IPv6 loopback, add bare
`::1` to the allowlist and use brackets in URLs.

1. Sign in and register `http://host.docker.internal:9000/webhooks/clio` on the
   Webhooks page. Docker's localhost refers to the API container. With a native
   backend, register `http://localhost:9000/webhooks/clio` instead.
2. Save the returned signing secret privately. In a separate PowerShell terminal
   in `clio-be`, set `$env:WEBHOOK_RECEIVER_SECRET` to that secret, then run
   `.\venv\Scripts\python.exe scripts/webhook_receiver.py --bind 0.0.0.0`.
   Bind to `127.0.0.1` instead when using a native backend. Permit Docker access
   through the host firewall if required. The receiver uses port 9000 by default.
3. Upload a short recording and let transcription reach Ready (requires working
   transcription/provider configuration), or explicitly start an eligible saved
   recording. Register before it reaches Ready: there is no historical backfill.
4. Confirm the receiver prints the verified event and delivery history shows
   Delivered / HTTP 204. Invalid signatures receive HTTP 400. The receiver prints
   events only, never the secret, and is a development aid without persistent deduplication.
5. Stop the receiver and trigger another Ready event to observe retries. Restart
   it to receive the pending retry; use Retry delivery if attempts are exhausted.

Turn `WEBHOOK_TESTING=off` and recreate containers to restore the standard policy.
Previously saved local HTTP callbacks are then rejected on delivery. Disable local
subscriptions when finished. Authentication, signing, retry and ownership rules
are identical in both modes. The options API adds `testing: boolean`; older
responses without it are treated as testing disabled by the frontend.
