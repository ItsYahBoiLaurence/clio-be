# Fathom recording architecture and decisions

Recorded on **2026-12-22** from the implemented source and the user's confirmed
choices. Product decisions are identified separately from implementation details.
The earlier logging receiver had confirmed live delivery; the complete
Fathom-to-B2-to-MAI flow still requires live verification.

## Execution boundary

**A separate Celery worker downloads and processes recordings.** The webhook
request verifies and durably accepts a meeting before returning `200` with its
submission and run IDs. Downloading the recording and generating the transcript
continue after that HTTP request has finished.

The API thread pool belongs to the FastAPI process. The Celery worker runs in a
separate process, represented by the `worker` service in Compose. Its task
orchestrates downloads, storage and processing; FFmpeg runs as a subprocess, and
MAI performs transcription remotely through OpenRouter.

| Component | Where it runs | Responsibility |
| --- | --- | --- |
| Webhook handler | FastAPI request/event loop | Read the bounded body, verify its signature and decode JSON. |
| Receipt service | FastAPI thread pool via `run_in_threadpool` | Validate meeting metadata, deduplicate and commit the submission, processing run and outbox entry. The request waits for this commit. |
| Job dispatcher | FastAPI lifespan task, with blocking work offloaded using `asyncio.to_thread` | Find due PostgreSQL jobs and publish their run IDs to Redis. |
| PostgreSQL | Existing database | Own meeting metadata, job status, source references, retry times, leases and chunk checkpoints. |
| Redis | Existing broker service | Carry Celery task messages containing run IDs. |
| Celery worker | Separate worker process/container | Claim a run, obtain/download the recording, store it in B2, invoke FFmpeg/MAI and publish final artifacts and status. |
| Backblaze B2 | Existing private bucket | Preserve original recordings, Fathom payload JSON, chunk results and final JSON/TXT. |
| Frontend | Browser, using authenticated Clio APIs | Show shared meetings in All uploads, poll status and request original/transcript access. |

The API also serves normal authenticated application requests and runs the
independent outgoing-webhook dispatcher when enabled. The Fathom download and
transcription stages belong to the Celery task.

## Request and recording flow

```mermaid
sequenceDiagram
    participant F as Fathom / download host
    participant A as FastAPI
    participant P as PostgreSQL
    participant R as Redis
    participant W as Celery worker
    participant B as Private B2
    participant M as MAI via OpenRouter

    F->>A: Signed meeting webhook with recording_id
    A->>P: Commit submission + run + outbox atomically
    P-->>A: Commit confirmed
    A-->>F: 200 with submission_id and run_id

    Note over A,R: API background dispatcher
    A->>P: Reserve due run for publication
    A->>R: Publish run ID
    R-->>W: Deliver clio.transcribe task
    W->>P: Claim run with ownership token and lease
    W->>F: Request recording download or check saved download_id

    alt Recording is still being generated
        F-->>W: processing + download_id
        W->>P: Save download ID and reschedule after 15 seconds
        Note over W: Release task and check again on a later claim
    else Recording is available
        F-->>W: Temporary media URL and file metadata
        W->>F: GET validated media URL
        F-->>W: Stream recording to temporary disk
        W->>B: Store original and meeting JSON with verification
        W->>P: Commit Saved + B2 source references under lease
        W->>B: Read stored original/version for shared pipeline
        Note over W: FFmpeg extracts and chunks audio
        loop Unfinished chunks, up to two MAI requests at once
            W->>M: Transcribe audio chunk
            M-->>W: Transcript segments and timing metadata
            W->>B: Save chunk result
            W->>P: Checkpoint completed chunk under lease
        end
        W->>B: Save final transcript JSON and TXT
        W->>P: Commit Ready and optional outgoing event/deliveries
    end
```

The dispatcher revisits due work on its polling cycle; the 15-second generation
delay is a scheduling threshold, rather than a guaranteed execution time.

### How Clio obtains the recording

The worker takes `recording_id` from the accepted event and calls the fixed API
base `https://api.fathom.ai/external/v1` using the backend `FATHOM_API_KEY`:

1. `POST /recordings/{recording_id}/download` requests a downloadable recording.
2. If generation is pending, its opaque `download_id` is checkpointed. A later
   worker claim calls
   `GET /recordings/{recording_id}/downloads/{download_id}`.
3. A completed response supplies the actual file URL, format and declared size.
   The worker downloads those bytes and enforces the expected size and existing
   recording-size limit.

Only that returned file URL is fetched. Meeting, playback and share URLs in the
webhook remain metadata. The API key is used for Fathom API calls; the media GET
uses the temporary signed URL without forwarding API or Clerk credentials.
Downloads validate public HTTPS destinations and pin the resolved address while
retaining TLS hostname verification. See [the intake guide](fathom-webhooks.md)
for supported formats, timeouts and detailed request/error contracts.

## Recorded decisions and rationale

The user explicitly chose to run Clio's MAI transcription again, retain the
original recording in Backblaze, and use a shared Fathom owner visible in All
uploads. Worker/queue execution extends the existing processing architecture.
Its rationale and consequences are recorded below as implementation decisions.

| Decision | Basis and reason | Consequence |
| --- | --- | --- |
| Run MAI on the original again | Explicit user choice; final output follows Clio's existing provider and artifact contract. | Additional transcription requests/cost. Fathom's supplied transcript remains source metadata. |
| Preserve originals and source JSON in private B2 | Explicit user choice to save the recording; retention of source JSON implements meeting provenance. | Stored recording references survive temporary Fathom download links. Original storage must succeed before transcription begins. |
| Use shared owner `integration:fathom` | Explicit user choice instead of matching the recorder's email to Clerk. | Meetings appear in All uploads. Browser mutation remains uploader-only; operators retry shared failures. |
| Execute download and processing in one Celery job | Reuse the existing worker, job ownership and checkpoint system. Keep long transfers and FFmpeg work outside the webhook request. | A claimed job occupies a worker slot during active downloading/processing. API and worker need separate running services. |
| Commit receipt before acknowledgement | Preserve accepted work across API termination or broker failure. | The submission/run/outbox are committed in one PostgreSQL transaction. An uncertain response can be retried using recording-ID deduplication. |
| Keep PostgreSQL authoritative and publish run IDs through Redis | Reuse durable status, lease and outbox recovery. | Duplicate/lost broker messages are handled through database eligibility and claims; Redis contains no recording or transcript payload. |
| Reschedule while Fathom generates the file | Avoid holding a worker slot solely to wait for generation. | Polling resumes through a later task, with a bounded waiting deadline. Pending generation does not consume failure attempts. |
| Process the B2 copy through the shared `audio-v1` pipeline | Uploaded videos and Fathom recordings use the same stored-source, integrity-check, chunking and finalization path. | The current implementation uploads the original to B2, removes the import temporary directory, then downloads the B2 copy into the processing temporary directory. This adds a storage read and transfer. |

These decisions supersede the temporary logging-only Fathom receiver. Their
acceptance and implementation context are also indexed in the
[architecture decision record](architecture-decisions.md#fathom-recording-ingestion-and-shared-ownership-2026-12-22).

## Durable state and recovery

Receipt creates one submission and one `audio-v1` run, uniquely identified by the
shared owner and a request key derived from Fathom's recording ID. The first
accepted payload wins. Subsequent deliveries return the same IDs without
replacing metadata or restarting Failed/Ready work.

The worker claims a due run using a short database transaction, a random ownership
token and a 90-second lease. A heartbeat thread renews the lease every 15 seconds.
Checkpoint and final-publication writes require the matching token and a live
lease. A task that cannot claim an eligible run performs no recording work.
The dispatcher can republish due work after API/broker outages or an expired
worker lease.

| Interruption or result | Persisted behavior |
| --- | --- |
| Database receipt fails | The webhook receives no successful acknowledgement; no partial submission/run/outbox transaction is retained. |
| Commit succeeds but the HTTP response is lost | A repeated delivery returns the existing submission and run IDs. |
| Redis is unavailable after receipt | PostgreSQL retains the queued run; the dispatcher retries publication. |
| Fathom is preparing the download | Save its download ID, set RetryScheduled and release the task until the next due claim. |
| Worker stops or loses its lease | Eligible work can be reclaimed. The stale worker cannot publish checkpoints, stored-source references or Ready state. |
| Transient provider, transfer or storage failure | Existing retry/backoff schedules another attempt, up to the failure limit; completed stored-source/chunk checkpoints are reused. |
| Terminal failure | Retain a sanitized error. An operator can explicitly retry the existing run using the command in the intake guide. |

External requests and object writes have **at-least-once** execution semantics.
An uncertain provider response can repeat a paid MAI request. Claim-specific B2
paths isolate stale writes, but a failed or lost claim can leave unreferenced
objects. Automatic orphan cleanup and broader retention policy remain open.

### Storage status and processing status

| Submission state | Processing run state | Meaning |
| --- | --- | --- |
| Importing | Queued, Processing or RetryScheduled | Meeting/job is durable; original storage has not been published. Size is unknown until import completes. |
| ImportFailed | Failed | Import failed before publishing a stored original. |
| Saved | Processing or RetryScheduled | Original and source JSON are in B2; transcription is still in progress or awaiting retry. |
| Saved | Ready | Final JSON/TXT references have been published after artifact storage. |
| Saved | Failed | The stored original remains available; transcription failed. |

An operator retry may briefly pair Queued with Importing or Saved, depending on
whether the original was already stored. Saved enables original access; Ready
enables final transcript access. When outgoing webhooks are enabled, the Ready
transaction also commits the event and recipient deliveries. Actual callback
delivery uses the API's independent dispatcher.

## Capacity and deployment implications

The Compose worker runs with `--concurrency=1`: one recording task at a time per
configured worker service. Inside a transcription task, up to two chunk requests
run concurrently. FFmpeg and temporary recording/audio files consume the worker
host's CPU and disk; MAI inference runs at the remote provider. Separate containers
can still share the same host's resources.

Generation waits release the task slot. Active transfers, B2 operations, audio
extraction and transcription continue to occupy it. Increasing the number of
workers increases aggregate provider requests and disk/CPU demand; the existing
implementation does not add a global provider-quota controller.

API and worker must use compatible releases and configuration. Configure the
Fathom signing secret in the backend environment and the Fathom API key in both
services; intake checks that the key is present, while the worker makes the
authenticated download API calls. Keep MAI, B2, Redis and transcription settings
aligned. Apply production commands using the existing project and both Compose
files in the [deployment runbook](deployment.md).

## Implementation map and verification boundary

| Source | Responsibility |
| --- | --- |
| [app/fathom.py](../app/fathom.py) | Signature/body checks, thread-pool receipt call and HTTP acknowledgement. |
| [app/fathom_ingestion.py](../app/fathom_ingestion.py) | Durable intake, recording download request/status handling, B2 import and operator retry. |
| [app/remote_media.py](../app/remote_media.py) | Bounded media streaming and validated HTTPS destination handling. |
| [app/main.py](../app/main.py), [app/dispatch.py](../app/dispatch.py) | API background publication/recovery loop. |
| [app/celery_app.py](../app/celery_app.py), [compose.yaml](../compose.yaml) | Redis/Celery task entry and separate worker service. |
| [app/processing.py](../app/processing.py) | Claims, leases, checkpoints, status and transcript reads. |
| [app/worker.py](../app/worker.py) | Source preparation, FFmpeg extraction, MAI chunk execution and artifact assembly. |
| [app/providers/openrouter_mai.py](../app/providers/openrouter_mai.py) | Authenticated OpenRouter transcription requests and provider response handling. |
| [app/webhooks.py](../app/webhooks.py) | Atomic Ready event/delivery creation and outgoing callback dispatch. |

The earlier implementation checks covered signed intake and mocked
Fathom/B2/MAI processing, retry recovery, stale leases, shared visibility and final
reads/events. They do not establish successful live recording retrieval or
representative transcription quality. Disposable PostgreSQL/Redis and native
FFmpeg scenarios were among the skipped checks. Follow the live verification
procedure in [the intake guide](fathom-webhooks.md#verification) before claiming
the integration works in production. MoM generation, Drive and Slack publishing
remain later stages.
