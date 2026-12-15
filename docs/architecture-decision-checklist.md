# Clio architecture decision checklist

This is the discussion agenda, not an approved architecture. Numbered items
remain open or partial until their choices are recorded in
[architecture-decisions.md](architecture-decisions.md). Questions below identify
what must be settled; they do not introduce new confirmed requirements.

## How we will work through this

Take one numbered topic at a time. Establish constraints, compare relevant options,
choose the minimum needed for the current stage, and record the choice, rationale,
consequences, and remaining questions. Do not silently choose a technology.

The order below is a proposed discussion order. Revisit earlier choices when a
later constraint requires it. Resolve relevant prerequisites before implementing
that feature; later-stage decisions do not all block ingestion development.

## A. Decisions before the ingestion MVP

| ID | Topic | Questions to resolve | Decision output |
| --- | --- | --- | --- |
| 01 | User authentication (partial) | Clerk, internal invite-only access, explicit route/router dependencies, and expiry-based verification are confirmed. API authentication and isolated local tests are implemented. Which sign-in methods, MFA, invitation administration, and overall session lifetime should be configured? | Remaining Clerk sign-in and administration policy. See ADR 01 and the authentication setup guide. |
| 02 | Authorization and ownership | Are submissions private to their creator, shared with a team, or visible company-wide? Who can upload, read, download, and delete? Are administrative roles or multiple organizations needed? | Ownership model and permission rules for submissions and originals. |
| 03 | Deployment constraints | Where can the API run? Are there existing infrastructure, region, data-residency, budget, or networking constraints? What environments and expected usage must be supported? | Hosting target, environments, operating constraints, and initial capacity assumptions. |
| 04 | Python tooling | Which Python version, dependency/environment tooling, lock strategy, and verification commands should development and CI use? | Reproducible environment and dependency workflow; existing files alone do not settle this choice. |
| 05 | Database and persistence | Which database and ORM/data-access approach fit the constraints? What submission, file, recording-source, ownership, and external-reference data must persist? How will schema migrations run? | Persistence stack, minimum data model, and migration approach. |
| 06 | Original-file storage | Which object-storage provider, region, and bucket arrangement will store originals? How will object identities, credentials, and references in the database work? | Storage provider and configuration, object naming/reference approach, and access boundaries. |
| 07 | Upload transport and grouping | Will uploads pass through FastAPI or go directly to storage? Will document files arrive together or individually before final submission? When is a group complete, and what happens to abandoned uploads? | Upload/finalization sequence and grouping lifecycle. Coordinate with file-size and hosting constraints. |
| 08 | Accepted files and limits | Which document and recording formats are accepted? What file-count, per-file, and per-submission limits apply? Are scanned documents accepted for storage even before OCR exists? What recording sizes and durations are expected? | Explicit validation and configurable limits, with document and recording policies separated. |
| 09 | Submission metadata | Beyond confirmed document fields, what validation applies to titles, descriptions, and capture dates? What metadata and attachment count does the video form need? | Document validation rules and a separately agreed recording input model. |
| 10 | Receipt status and failures | When may the API report successful receipt? How are partial uploads, storage/database failures, retries, duplicate submissions, and cleanup handled? What integrity verification is needed? | Receipt/failure states, consistency and integrity rules, and retry/idempotency behavior. Receipt must not imply processing. |
| 11 | Original-file access and retention | How will authorized users open recordings referenced by MoM? What link format and access lifetime are appropriate? How long are originals kept, and what deletion/backup obligations apply? | Recording-link behavior, retention/deletion policy, and applicable backup expectations. |
| 12 | API contracts | What paths, methods, request/response schemas, identifiers, status codes, and error shapes expose the agreed intake flows? What browser/CORS requirements follow from frontend deployment? | Frontend/backend contract for documents and uploaded recordings, based on decisions 01-11. |
| 13 | Operational readiness | What secrets/configuration, logging, monitoring, health checks, storage cleanup, backup/recovery, and CI checks are needed for the first deployment? Who operates it? | Minimum deployment and support checklist with meaningful acceptance checks. |

## B. Decisions before Fathom intake

These block Fathom implementation, not necessarily document or uploaded-video intake.

| ID | Topic | Questions to resolve | Decision output |
| --- | --- | --- | --- |
| 14 | Fathom trigger and access | What triggers intake: a webhook, polling, or a user action? Which accounts/recordings are eligible? What authentication, permissions, event verification, and duplicate-event behavior does the current official API support? | Verified integration mechanism, credentials/permissions, and intake contract. |
| 15 | Fathom media and transcripts | Can original media actually be downloaded, and how? What happens if only metadata, a playback link, or a transcript is available? Will existing transcripts be reused? | Verified media retrieval/storage behavior, source-specific receipt states, and transcript policy feeding the shared recording workflow. |

Verify current official Fathom API/webhook documentation before choosing these
mechanisms. Record supporting documentation links and verification dates. A share
URL or event is not proof of downloadable or stored video.

## C. Decisions before later processing and delivery

These are intentionally deferred from the ingestion MVP. Preserve extension points
without implementing these capabilities yet.

| ID | Topic | Questions to resolve | Decision output |
| --- | --- | --- | --- |
| 16 | Processing execution | When and how does processing start? Are workers/queues needed? How will retries, timeouts, concurrency, failures, and reprocessing work? | Processing orchestration and lifecycle, separate from successful intake. |
| 17 | Document extraction | Which parsers/providers support the accepted formats? Is OCR needed for scanned files? How will files in one submission combine while preserving source references? | Extraction/OCR approach and combined-submission behavior. |
| 18 | Recording transcription and visual analysis | Which audio extraction and transcription providers will be used? What languages, timestamps, and speaker information are needed? Is visual analysis included, excluded, or deferred? | Shared recording-processing contract and provider choices, with audio prioritized. |
| 19 | AI generation and output | Which AI provider/model and data-handling constraints apply? What output structure and quality checks are needed for MoM, decisions, and action items? How are original-media references carried through? | Generation contract, provider choices, and evaluation criteria. |
| 20 | Review and publishing control | Are generated results published automatically or reviewed/edited first? Who can approve, regenerate, or republish? | Review and publication lifecycle and permissions. |
| 21 | Google Drive delivery | Which account authorizes delivery? Which folders can AI choose among, and what constraints govern that choice? What format, sharing permissions, and update/retry behavior are needed? | Drive integration, AI folder-selection boundaries, and delivery behavior. |
| 22 | Slack delivery | Which workspace/channels and credentials are used? What content is posted, who may trigger publication, and how are failed or repeated deliveries handled? | Slack integration, message contract, and delivery behavior. |

## Completion rule

A topic is resolved only when its needed choices and consequences are documented
in the decision record. Mark partial decisions explicitly, keep unanswered parts
open, and distinguish user-approved choices from proposed defaults. Do not require
all later-stage topics to be resolved before starting the ingestion MVP.
