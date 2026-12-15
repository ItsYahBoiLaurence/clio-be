# API authentication

Clio protects selected endpoints and routers using Clerk session tokens. Health
remains public. Roles and resource ownership will be designed separately.

## Local setup

1. In your Clerk development instance, select **Invite-only** under Access mode.
   Invite internal staff only. Sending invitations while using Open mode does not
   restrict signup. No Clerk Dashboard configuration is performed by this code.
2. Copy `.env.example` to `.env`. Set the instance's secret key and exact Frontend
   API issuer URL (the session token's `iss`). Set `CLERK_AUTHORIZED_PARTIES` to a
   JSON array of the frontend origins you actually use, without trailing slashes.
   Keep secrets out of Git and chat. The backend does not need a publishable key.
   Local Vite uses port 5173. The local example lists both `http://127.0.0.1:5173`
   and `http://localhost:5173`; include both to support either browser address.
   Optionally set
   `CORS_ALLOWED_ORIGINS` to a separate JSON origin list; otherwise CORS uses the
   validated authorized-parties list. Wildcards, paths, and empty lists are
   rejected. CORS and token-origin validation enforce their lists independently.
3. Install dependencies and run from the repository root:

   ```powershell
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   .\venv\Scripts\python.exe -m uvicorn app.main:app --reload
   ```

Configuration is validated at startup, so even the public health endpoint needs
the application to have valid configuration. Restart after changing environment
settings. The example origin is illustrative, not an approved deployment domain.

## Test a request

Sign in as an invited user through a frontend using the same Clerk development
instance. Retrieve a fresh session token with Clerk's frontend `getToken()` method
and send it in the Authorization header. Refresh the token when it expires.

```powershell
# Set CLIO_SESSION_TOKEN in your local terminal to a fresh token; never commit it.
curl.exe http://localhost:8000/health
curl.exe http://localhost:8000/auth/me
curl.exe -H "Authorization: Bearer $env:CLIO_SESSION_TOKEN" http://localhost:8000/auth/me
```

Expect health to return `200`, unauthenticated `/auth/me` to return `401`, and an
authenticated request to return `200` with `{"user_id":"user_..."}`. Alternatively,
open `/docs`, select **Authorize**, and enter the session token in the Bearer field.
Cookie-only requests are rejected. Frontend CORS configuration is a separate
integration concern; authorized parties validate signed token claims, not CORS.

## Browser CORS and the frontend contract

`app/cors.py` loads settings when the middleware stack starts. It permits exact
configured origins, GET, and the Authorization/Content-Type headers. OPTIONS
preflight is handled without a Clerk token; the actual `/auth/me` request still
requires one. Cookie credentials are disabled because authentication uses a Bearer
header. Allowed-origin responses include CORS headers on authentication errors
and key-service failures as well as successful requests. Extend the method/header
allowlist when adding endpoints that need other methods or headers.

`GET /auth/me` publishes the `CurrentUserResponse` OpenAPI schema with required
`user_id: string`. The frontend validates a nonempty ID before showing a connected
state. Both apps must use the same Clerk instance, and the token's authorized
party must match the actual browser origin. The frontend pins Vite to
`http://127.0.0.1:5173`; `localhost` is a different origin.
Both addresses are explicitly listed in the local environment and example for
Clerk validation and the default CORS allowlist. Changing `.env` requires a
backend restart because settings and the middleware policy are cached.

The live health endpoint, allowed/denied preflight, and unauthenticated response
were verified on 2026-12-15. Both local addresses now pass live preflight; an
untrusted origin is still rejected. The earlier localhost 400 was reproduced as
`Disallowed CORS origin` and corrected in the local allowlist. Browser sign-in
controls render; real authentication
still needs an invited user to sign in and exercise the frontend connection check.

## Protect an endpoint

```python
from app.auth import CurrentUser

@app.get("/example")
async def example(user: CurrentUser):
    return {"user_id": user.user_id}
```

For a whole router, including endpoints that do not need identity in their body:

```python
from fastapi import APIRouter, Depends
from app.auth import require_auth

router = APIRouter(dependencies=[Depends(require_auth)])
```

Routes without the dependency remain public. Developers must explicitly apply it
to new protected operations. `AuthenticatedUser` contains `user_id` and
`session_id`; it grants no resource-specific permissions.

## Verification and failures

The official Clerk SDK verifies signatures and timestamps, fetching and caching
signing keys for the configured Clerk instance. Clio requires the configured
issuer and frontend origin plus user ID, session ID, and numeric expiry claims.
Only user session tokens are accepted. No user/session status lookup runs on each
request: an issued token remains valid until expiry plus the SDK's five-second
clock tolerance, including after revocation. Session duration and sign-in methods
are still open product choices.

Missing or invalid credentials produce `401` and `WWW-Authenticate: Bearer`.
Clerk key-service outages produce `503`; protected handlers never run when
verification fails. Token contents and secret keys are not returned or logged.

Run the isolated verification suite with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests use generated signing keys and mocked key retrieval. A real Clerk session
smoke test requires your configured instance and frontend sign-in.
The suite also checks CORS preflight, origin/method/header restrictions, readable
401/503 responses, separate CORS configuration, and the OpenAPI identity schema.
It verifies signed Clerk-style tokens and preflight for both local addresses.

References: [Clerk Python SDK](https://github.com/clerk/clerk-sdk-python/tree/v7.2.0),
[access restrictions](https://clerk.com/docs/guides/secure/restricting-access), and
[session model](https://clerk.com/docs/guides/how-clerk-works/overview).
[FastAPI CORS](https://fastapi.tiangolo.com/tutorial/cors/) and
[Clerk cross-origin requests](https://clerk.com/docs/guides/development/making-requests)
were checked for this integration.
