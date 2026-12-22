# Backend development with Docker Compose

Fathom ingestion uses the same API/Redis/worker services. Configure
FATHOM_WEBHOOK_SECRET/FATHOM_API_KEY and enabled MAI transcription in the backend
environment, then rebuild/recreate both API and worker. No new service or schema
change is needed. See [Fathom ingestion](fathom-webhooks.md).

The [Fathom execution architecture](fathom-architecture.md) explains how FastAPI's
thread-pool receipt, API dispatcher and separate Celery worker cooperate, including
the shared media pipeline, concurrency and recovery decisions.

For the deployed Linux server, use the [production deployment runbook](deployment.md).
It records project `clio-production`, both Compose files, release images and
Nginx's upstream on host port 8001. Commands below select the development stack.

Optional webhook delivery uses the API's independent dispatch loop and PostgreSQL;
no additional container or broker is needed. The initializer also registers the
additive webhook tables. Disabled by default; configure the same encryption key,
enable flag and callback-host allowlist in API/worker environments before use.
See [webhook setup](webhooks.md).

From `clio-be`, run `docker compose up --build`. From the shared workspace,
`npm run dev` runs Vite plus the same Compose backend. Docker Desktop must use
Linux containers. The API is available at http://localhost:8000 and /health.
Stop the previous native backend before starting Compose if port 8000 is occupied.

Three long-running containers share a network: FastAPI, Redis and Celery. A
one-shot initializer applies the additive schema, including clio_processing_outbox.
Redis uses AOF and the redis-data named volume, without a published host port.
Python 3.12 and FFmpeg/ffprobe are bundled in the application image, running as
UID 10001. PostgreSQL and B2 remain the existing external services.

## Configuration

Copy `.env.example` when starting a new checkout and supply actual backend
credentials privately. The image excludes environment files and local media.
Compose injects `.env` at runtime and sets REDIS_URL to redis://redis:6379/0.
Never paste full `docker compose config` output; use `config --quiet` to validate.

For this developer's local upcoming-upload test, TRANSCRIPTION_ENABLED is now
true. The example stays false. Use app.providers.openrouter_mai, 300-second
chunks, clean transcription and the backend OpenRouter key. English and Filipino
are autodetected. Restart containers after environment changes.

Only a first transition to Saved creates automatic jobs. Existing Saved dummy
submissions are never backfilled, including after repeated completion requests.
The uploader can still explicitly request an old video's transcription.

## Recovery

Saved and the processing run/outbox insert commit in one PostgreSQL transaction.
The API dispatch loop reserves up to 25 due runs every five seconds, publishes
run IDs to Redis outside database transactions, and retries unclaimed dispatches
after 60 seconds. Failed publication delays five seconds and leaves the upload
Saved. Missing outbox entries for eligible runs are rebuilt. No scan of Saved
submissions creates processing runs.

Celery uses JSON messages, late acknowledgement, worker-loss redelivery,
prefetch=1 and one recording slot. Two chunk requests can run concurrently.
Redis result storage is disabled: PostgreSQL owns states, attempt limits,
availability times, 90-second leases and 15-second heartbeats. Claim-by-run-ID
rejects duplicate/active/terminal tasks, and ownership tokens fence stale writers.

After worker death or Redis message loss, the API loop republishes eligible work.
Recovery therefore requires a running API. Completed chunk artifacts in B2 are
reused; temporary audio can be reconstructed from the original recording.
Uncertain in-flight provider responses can still cause repeated paid requests.
Three failed attempts become Failed and require an explicit uploader retry.

## Operations

`docker compose logs -f api worker` follows progress. `docker compose ps` shows
service status. `docker compose restart worker` restarts workers. API source is
mounted for reload; worker code/dependency changes require `up --build` to recreate
the image/container. Shutdown allows two minutes for a recording to finish,
then database lease recovery handles interrupted work. `docker compose down`
stops the stack and preserves Redis volume and external storage/database data.

If the external database times out during initialization, API/worker startup is
blocked; check network access and rerun `docker compose up --build`. A transient
Supabase timeout occurred during verification and startup passed on retry.

## Verification

Build and configuration validation passed. The separate test stack is run with:

```
docker compose -f compose.test.yaml up --abort-on-container-exit --exit-code-from tests
```

This uses disposable pg-test/redis-test services and no application credentials.
55 test executions passed, including inherited scenarios against PostgreSQL,
concurrent claim exclusion, Redis message loss/republication, stale leases,
outbox failure recovery, dummy-video exclusion, and real FFmpeg chunk extraction.
Some inherited unit scenarios execute twice; these are not 55 distinct scenarios.
A synthetic Celery task was killed after checkpointing; a replacement worker
resumed it through Redis/PostgreSQL without losing the checkpoint. The test
advances lease expiry rather than waiting 90 seconds. Authenticated browser upload
verification remains outstanding. Existing provider smoke verification is
documented separately.
