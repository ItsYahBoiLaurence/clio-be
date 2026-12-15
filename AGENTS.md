# Clio backend guidance

Read this file before backend work. Inspect the existing implementation and read
`docs/architecture-decisions.md` if it exists. Preserve existing instructions and
work. Implement application features only when requested.

## Confirmed requirements

### Purpose and immediate MVP

- Clio is an internal application that collects documents and meeting recordings
  and eventually generates minutes of meeting (MoM), decisions, action items, and
  references to original media.
- The backend uses Python and FastAPI. The planned frontend uses React. Users are
  internal only, Clerk is the confirmed authentication provider, and access is
  invite-only using Clerk's Invite-only access mode. Sign-in methods,
  session/token integration, and backend authorization remain open; see ADR 01 in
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

Keep these open until explicitly resolved and recorded:

- Database and ORM; Python dependency/environment tooling; hosting and deployment.
- S3 or alternative storage provider; recording-link format; recording access
  permissions and retention.
- Clerk sign-in methods, session/token integration, and backend authorization
  (provider and invite-only admission selected; remaining design is open).
- Uploading through FastAPI versus directly to object storage; individual document
  uploads before final submission versus a combined multipart request.
- Processing workers, queues, and retry mechanisms.
- Parsing, transcription, and AI providers; inclusion of visual analysis.
- Supported document formats, file-count/size limits, and scanned-document handling.
- Video-form metadata, attachment count, typical duration, and maximum file size.
- API paths, methods, schemas, status model, and error contracts.
- Fathom trigger, media retrieval mechanism, and use of existing transcripts.
- Automatic publishing versus review/editing before publishing.

Do not select PostgreSQL, SQLite, Redis, Celery, or other technologies and describe
them as user-approved decisions. Existing `requirements.txt` and local environment
files describe the current repository, not a confirmed long-term tooling choice.
