# Upload storage setup and troubleshooting

The upload API uses PostgreSQL for submission metadata and the existing private
Backblaze B2 bucket for file bytes. `/health` is a liveness check; it does not
establish that database tables, storage permissions, or bucket CORS are ready.

## Database

Set `DATABASE_URL` in the backend `.env` using a PostgreSQL connection string.
Preserve percent-encoding in credentials. Do not append Prisma-specific
`pgbouncer=true`: psycopg rejects it as an invalid connection option. The engine
uses `prepare_threshold=None` so the existing Supabase transaction pooler on
port 6543 can safely execute repeated queries. Keep required connection options
such as `sslmode=require` when supplied by the database provider.

From `clio-be`, apply the additive schema setup:

```powershell
.\venv\Scripts\python.exe -m app.uploads
```

It creates the missing `clio_submissions` table and indexes, without dropping
unrelated objects. It can be repeated safely. Restart the backend after `.env`
changes: settings and database/storage clients are cached.

## Backblaze

Use the exact existing bucket name: the current local environment uses
`B2_BUCKET=clio-bucket`, not `clio`. Endpoint and region must match its account.
Keep credentials in the backend `.env`; examples contain placeholders only.

The backend needs access to initiate/list/complete/abort multipart uploads,
inspect objects, sign object access, and list/delete expired upload versions.
Maintain the existing private bucket and access rules.

The bucket's S3 CORS must separately allow browser PUTs. The applied
`clio-browser-uploads` rule allows:

- Origins: `http://127.0.0.1:5173` and `http://localhost:5173`
- Method: `PUT`
- Request header: `Content-Type`
- Preflight cache: 3600 seconds

Preserve other bucket rules and add deployment origins deliberately. No public
read access or browser-readable ETag is required; the API lists and validates
uploaded parts. FastAPI's own CORS policy covers the authenticated API calls,
not these direct browser-to-storage transfers.

## Understanding 503s

Database and storage SDK failures return the existing generic 503 `detail`
response. Sanitized `clio.infrastructure` logs identify the route template or
maintenance operation, exception class, and recognized database/storage code.
They deliberately omit exception messages, request data, signed URLs, and DSNs.
`ProgrammingError` at creation can indicate a bad database option or missing
schema; `NoSuchBucket` at multipart initialization means the configured bucket
cannot be found. A browser storage CORS rejection is a separate transfer failure.
Clerk signing-key outages retain their existing authentication-service 503.

## Regression checks

The frontend now exposes personal recent uploads with `scope=mine`, 25-entry
offset pagination, and original downloads through the existing file-access
endpoint. No schema or endpoint changes were necessary. `tests/test_history.py`
verifies owner filtering, ordering, pagination, and Saved-only download access
against an isolated in-memory database with mocked storage. It does not change
the existing broader read authorization policy.

Run `venv\Scripts\python.exe -m unittest discover -s tests -v`. All tests mock
external infrastructure, and authentication tests mock background cleanup so
they never run maintenance against the developer's database or bucket.

The 2026-12-15 repair removed the invalid database option, created the missing
table, corrected the bucket name, and applied the CORS rule. Both local origins
passed real bucket preflight checks. Real database/B2 transfers using an isolated
authentication override saved two grouped documents and a two-part synthetic video
payload. Repeated creation requests reused the submission ID. Only the test's own
records and stored object versions were removed afterward. These checks verify
the upload protocol, not video decoding or a real Clerk session. An actual
invited-account browser smoke test remains separate.

## Fathom source extension (2026-12-22)

Shared Fathom recordings reuse the existing submissions, transcription runs and
outbox, with no schema change. Public submission responses add `source` (upload
or fathom) and nullable `source_recording_id`. Fathom imports use Importing /
ImportFailed states and size zero until the actual original is stored. Existing
browser upload creation, limits, statuses and expiry behavior are unchanged.
All uploads uses the existing `scope=all` permission. See
[Fathom ingestion](fathom-webhooks.md) for the source-specific contract.
