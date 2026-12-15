# Clio architecture decision record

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
| 01 - User authentication | Partial | Internal users only; Clerk and invite-only admission selected. Sign-in methods and integration details remain open. |
| 02-13 - Remaining ingestion MVP decisions | Open | See checklist; no selections approved. |
| 14-15 - Fathom integration | Open | Requires verification of current official documentation. |
| 16-22 - Processing and delivery | Open / later stage | Deferred from ingestion implementation. |

Split grouped index rows into individual entries as topics are discussed. Use
**Proposed** for recommendations awaiting a choice, **Partial** when some choices
remain open, **Accepted** for explicit user decisions, and **Superseded** when an
accepted choice is replaced. Keep the reason and replacement reference for history.

## ADR 01 - Internal authentication with Clerk

- **Status:** Partial. Audience, provider, and invite-only admission accepted;
  remaining design open.
- **Date:** 2026-12-15.
- **Context:** Clio is for internal users and needs authentication across the
  planned React frontend and FastAPI backend.
- **Decision:** Use Clerk for authentication with its Invite-only access mode.
  Invite internal users only; public self-service signup is not allowed.
- **Rationale:** Explicit user preference. No provider comparison or cost/feature
  approval is implied.
- **Consequences:** Future implementation must configure Clerk's Invite-only
  access mode and integrate Clerk with the frontend and backend. Invitation
  management and the sign-in experience still need to be defined.
  Choosing Clerk alone does not define permission to read or modify submissions;
  authorization and ownership remain ADR 02.
- **Options considered:** Clerk selected directly by the user. Invite-only access
  was selected after discussing invitations versus company-email-domain admission.
  Invitations alone do not restrict an application configured for Open access;
  configure the Invite-only access mode when implementation is requested.
- **Open questions:**
  - Which sign-in methods are enabled, and is MFA required?
  - Who manages invitations, and through which administrative workflow?
  - How does FastAPI verify Clerk identity, and what frontend token/cookie flow
    and environment configuration will be used?
  - What session lifetime and access-removal behavior are required?
  - How will local development and test identities work?
- **Evidence:** User: "The users will just be internals. I want to use clerk for
  the authentication part." Then: "Sure, invite-only" in response to the
  invitation-only versus company-domain admission choice.
- **Official documentation checked on 2026-12-15:**
  [Restricting access](https://clerk.com/docs/guides/secure/restricting-access) and
  [Inviting users](https://clerk.com/docs/guides/users/inviting).
  Clerk documents Invite-only mode and domain allowlisting as different admission
  mechanisms. Invite-only admission does not select a sign-in method; actual
  Clerk configuration has not been performed during this documentation work.

## Decision entry template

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
