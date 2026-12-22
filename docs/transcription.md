# Recording transcription foundation

Fathom ingestion update (2026-12-22): accepted Fathom meetings now enter the same
audio-v1 run/outbox and worker. Before audio extraction, a lease-owning worker
downloads and preserves the original and source JSON in B2, then atomically marks
the shared submission Saved and publishes the B2 source snapshot. Until then,
submission status is Importing (or ImportFailed after terminal failure), with
unknown size zero and no original download. The normal MAI/artifact/Ready path
continues after storage. This is an exception to the uploaded-video Saved-to-run
handoff described below. See [Fathom setup and recovery](fathom-webhooks.md).

Optional transcript-ready broadcasts are implemented separately from Celery job
dispatch. With webhooks enabled, final Ready atomically records an event and
per-subscriber deliveries after artifact storage. They contain application IDs,
not transcripts or download permission. See [webhooks](webhooks.md).

Compose update (2026-12-16): use `docker compose up --build` for FastAPI, Redis
and a Celery worker with PostgreSQL outbox/checkpoint recovery. Local upcoming
uploads now have transcription enabled; existing Saved dummy videos are excluded
from automatic enqueue. See [Docker setup](docker.md), which supersedes the
standalone polling-worker startup notes below. Older activation-gate statements
below describe the earlier verification stage.

Implemented 2026-12-16, including the OpenRouter MAI adapter. English/Filipino
meetings use automatic language detection and clean transcription by default.
A real five-second synthetic English sample returned correct text, speaker labels,
word timestamps, generation ID and usage. Filipino/mixed-language quality and
authenticated browser uploads remain unverified. MoM generation, Drive and document
extraction remain later phases; Fathom ingestion is implemented as described above.

## Setup and activation

The additive `python -m app.uploads` schema setup registers
`clio_transcriptions` alongside the original submissions table. It preserves
existing records. This setup was applied to the configured database on 2026-12-16.
Transcription defaults to disabled. Existing Saved videos are never backfilled
automatically. Restart FastAPI after configuration changes.

Before activation, install FFmpeg and ffprobe on the worker's PATH and verify
them locally. FFmpeg/ffprobe 9.1 were installed through WinGet for the current user;
restart existing terminals/dev processes to pick up the new PATH. Provide enough
temporary disk for the original video plus decoded 16 kHz mono PCM audio. The
worker streams originals to disk, chooses the default audio stream (otherwise the
first), and removes temporary files after each attempt.

After implementing and verifying the provider adapter, configure backend-only:

```dotenv
TRANSCRIPTION_ENABLED=false
TRANSCRIPTION_ADAPTER=app.providers.openrouter_mai
TRANSCRIPTION_CHUNK_SECONDS=300
OPENROUTER_API_KEY=<set privately>
TRANSCRIPTION_STYLE=clean
TRANSCRIPTION_PHRASES=[]
```

The adapter is implemented. Keep TRANSCRIPTION_ENABLED false until representative
recording quality and authenticated browser checks pass, then enable it in the API
and worker environment. Run the worker separately from FastAPI:

```powershell
.\venv\Scripts\python.exe -m app.worker
```

The worker refuses startup without enabled configuration, both media executables,
and a loadable adapter. The API and worker use the existing PostgreSQL and private
B2 settings. The API must also be enabled to create/request jobs.

## Adapter implementation and contract

The adapter uses the installed httpx client to POST base64 WAV JSON to
`https://openrouter.ai/api/v1/audio/transcriptions`, selecting
`microsoft/mai-transcribe-2.5`. It pins Azure routing without fallback, requests
verbose segments/words and diarization, and omits language. Clean/verbatim and
optional phrase hints are backend settings. The key is a SecretStr, excluded from
configuration snapshots. Requests have a conservative 20 MB serialized-body cap
and a pre-encoding size check, with 10-second connect/30-second write/90-second read
timeouts. Five-minute chunks are the new default; saved run chunk durations remain
fixed. Restore original provider/options to resume a run with completed chunks.

Provider authentication/billing/input rejection errors are terminal provider errors,
distinct from media decode errors. Network errors, 408/429 and server errors use
the durable worker retry mechanism; numeric/date Retry-After is honored. Provider
error bodies are not persisted or logged. Silence is accepted; nonempty text
without structured segments, malformed timestamps and invalid speakers are rejected.
Final JSON additionally contains global `words`, per-chunk `requests` metadata
(generation ID and usage when supplied), and the nonsecret configuration snapshot.

`create_adapter()` returns an object with `name`, `model`,
`validate_configuration()`, and thread-safe `transcribe(path: Path)` methods.
Validation must reject missing credentials or unsupported settings before jobs
are claimed. Credentials remain backend-only. Implement bounded connection/read
timeouts and verify actual provider audio-size/duration limits against the default
five-minute WAV chunks before enabling the feature. Lower chunk size if required.

`transcribe` returns a JSON-serializable dictionary containing `segments`, each
with chunk-relative `start`/`end` in seconds, `text`, and optional anonymous
`speaker` (string/integer/null). An empty list represents no detected speech.
Preserve provider response metadata alongside this normalized field; chunk
artifacts retain the returned dictionary. Request timestamps and diarization.
Use `RetryableProviderError(retry_after=seconds)` for throttling, including the
provider's Retry-After delay. Adapt permanent input failures to
`PermanentMediaError`. No automatic provider fallback is configured.

## Data and recovery

The final Saved transaction inserts a unique run per submission/file/pipeline.
All files in the group must be stored first. Source bucket/key/version/ETag and
chunk duration are snapshotted. A repeated completion cannot enqueue duplicates.
The original upload status stays Saved throughout processing and failure.

Runs use short PostgreSQL `FOR UPDATE SKIP LOCKED` claims, a random ownership
token, 90-second leases and 15-second heartbeats. Every checkpoint checks ownership
and lease expiry. One worker processes a recording at a time with at most two
concurrent provider requests; more worker processes can claim other recordings.
Polling is three seconds. Rate throttling stops scheduling subsequent batches.
Transient failures use exponential delay plus jitter and a maximum of three
attempts, respecting Retry-After. Crashed workers resume after lease expiry.
External API execution is at least once; uncertain provider responses can repeat
paid requests. Completed persisted chunks are reused.

Audio chunks are contiguous, non-overlapping segments; words crossing an exact
boundary may need quality evaluation with the verified provider. Global timestamp
offsets preserve the original timeline. Speaker IDs are explicitly chunk-scoped.
There is no cross-chunk identity inference or full-meeting diarization.

Private B2 artifacts live under `clio-derived/{run_id}/{claim_token}/`.
Chunk artifacts store normalized segments and adapter output; final JSON stores
source provenance, model/provider, and timed segments. TXT is readable timestamped
text. Only a lease-owning worker can publish final artifact references. No new
automatic deletion or retention policy is introduced; orphaned artifacts from
lost leases require a future retention decision.

## HTTP contract

All routes require the existing Clerk Bearer token. Any signed-in user may read;
only the uploader may start/retry. Personal history listing remains unchanged.

| Request | Result |
| --- | --- |
| GET `/submissions/{sid}/processing` | `{enabled, files}` with file IDs, run/status/stage, completed/total chunks and sanitized error where present |
| POST `/submissions/{sid}/files/{fid}/transcription` | 202 processing summary; requires Idempotency-Key; starts only that legacy Saved video or retries Failed work |
| GET `/submissions/{sid}/files/{fid}/transcript` | Completed JSON transcript |
| GET `/submissions/{sid}/files/{fid}/transcript/access?format=txt` | `{url}` signed for 300 seconds; `json` also supported |

States: NotStarted, Queued, Processing, RetryScheduled, Ready, Failed.
Stage reports Downloading, Extracting, Transcribing, Assembling, Waiting or Complete.
Unavailable transcripts and unsaved/non-video start requests return 409; disabled
start returns 503; unauthorized mutation returns 403; missing resources return 404.
Repeated start requests return existing work. Retry keys are retained so repeating
a request after an uncertain response does not reset a subsequently Failed run.
Ready transcripts cannot be regenerated by this API.

## Verification and operations

Run the backend unittest suite. New isolated SQLite tests cover unique enqueues,
Saved-to-job handoff, permissions, retry keys, lease expiry/stale writers,
no-audio failure, timestamp/speaker normalization, and mocked worker artifact
assembly/checkpoint reuse. SQLite tests do not verify PostgreSQL concurrent locking.
Adapter tests mock HTTP and cover request options, language omission, silence,
validation, failures and timeouts. A generated 31-second video was decoded with
real FFmpeg across two chunks, verifying global word timestamps and speaker scope.
31 backend tests and 22 frontend tests pass. The real short provider test passed;
live bucket-to-worker processing, disposable PostgreSQL concurrent-claim testing,
representative Filipino quality and real Clerk browser verification remain outstanding.

Before activation: verify concurrent claims using a disposable PostgreSQL database,
then a real short and long recording through the verified adapter, including a
restart and throttling. Observe queue depth/oldest available_at, Failed counts and
Processing updated_at/lease_until in clio_transcriptions. Worker logs include run
IDs and exception categories, excluding transcripts, credentials and signed URLs.
Multiple workers increase API concurrency; configure resource-wide quota controls
in the adapter before scaling beyond the initial local worker.
