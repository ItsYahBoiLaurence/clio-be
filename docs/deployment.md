# Clio backend production deployment runbook

Recorded on **2026-12-22** from the server's Docker output, Compose override,
Nginx configuration, and the operator's confirmation that Fathom delivery works.
Commands below run in **Bash on the Linux server**. This document covers backend
deployment; frontend build/setup remains in the
[workspace deployment guide](../../DEPLOYMENT.md).

## 1. Know which deployment you are changing

| Setting | Production | Development |
| --- | --- | --- |
| Compose project | `clio-production` | `clio-backend` |
| Compose files | `compose.yaml` + `compose.production.yaml` | `compose.yaml` |
| API container | `clio-production-api-1` | `clio-backend-api-1` |
| Image | `clio-backend:${CLIO_RELEASE}` | `clio-backend:dev` |
| Host API address | `127.0.0.1:8001` | `127.0.0.1:8000` |
| Container API port | `8000` | `8000` |
| API source | Copied into the release image | Mounted from `./app`, with reload |
| Public traffic | Nginx forwards to host port `8001` | No public upstream in the supplied Nginx configuration |

Server checkout: `/home/zeto/clio/clio-be`.
Public API: `https://clio-api.ourwebtesting.xyz`.

**Every production Compose command must use `-p clio-production` and both files.**
Plain `docker compose up` selects development. Changing Nginx to port `8000`
switches public traffic to development; it does not update production.

Both configurations inherit `.env` from the same checkout. Separate Compose
projects have separate containers/networks/Redis volumes, but do not isolate the
external PostgreSQL database or B2 bucket configured in that file.

## 2. Choose the deployment action

| Change | Build a new release image? | Apply it to |
| --- | --- | --- |
| API route or other API-only code | Yes | API |
| Worker code, shared processing contracts, or Python dependencies | Yes | API and worker as required by the change |
| New database tables | Yes | Run the release's initializer before deploying dependent services |
| `.env` value or secret only | No | Recreate each service that uses the changed value |
| Nginx configuration only | No | Validate and reload Nginx |
| Markdown documentation only | No | No running service needs an update |

A restart uses the existing container environment and image. A recreation loads
the selected image and current Compose environment. Production code changes need
a new image because the production override removes the development source mount.
[Docker's production guidance](https://docs.docker.com/compose/how-tos/production/)
describes the build/recreate workflow.

## 3. Deploy a new release

Run each step only after the previous step succeeds. A single API container is
replaced during deployment, so a brief interruption is possible.

### Record the current state and update the checkout

```bash
cd /home/zeto/clio/clio-be
git status --short
git rev-parse HEAD
docker inspect --format '{{.Name}} {{.Config.Image}}' \
  clio-production-api-1 clio-production-worker-1
```

Record the current API and worker image tags separately, plus the source commit,
for rollback. An API-only release can leave the worker on an earlier tag. Keep
those previous images available.

On the intended release branch, after preserving any local changes, update the
checkout through your normal Git workflow. For a clean tracked branch:

```bash
git pull --ff-only
```

### Select a fresh release tag

Edit the existing server `.env` privately:

```bash
nano .env
```

Set `CLIO_RELEASE` to an unused tag. For example, if `release-003` has not been used:

```dotenv
CLIO_RELEASE=release-003
```

Retain the existing credentials and application settings. Fathom ingestion needs
that webhook's full `FATHOM_WEBHOOK_SECRET`, a private `FATHOM_API_KEY` with recording
download access, and enabled MAI transcription/B2 configuration in API and worker.
Deploy both services on this release. See [Fathom setup](fathom-webhooks.md).

Earlier troubleshooting used `export CLIO_RELEASE=...`. A shell value takes
precedence over `.env`, so clear it after saving the file:

```bash
unset CLIO_RELEASE
```

The commands below then use the tag saved in `.env`. Use a new tag for every
release; rebuilding an old tag would overwrite the rollback image reference.
[Compose interpolation precedence](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)
explains the shell/`.env` behavior.

### Validate and build

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml config --quiet
docker compose -p clio-production -f compose.yaml -f compose.production.yaml build api
```

The override gives `api`, `worker`, and `migrate` the same release image name.
Building `api` therefore prepares the image for all three. `config --quiet`
validates without printing resolved secrets. A failed build leaves existing
running containers in place; resolve the error before continuing.

### Apply database initialization when the release requires it

Skip this step for the Fathom ingestion release if the existing submission,
transcription and outbox tables are initialized: it has no schema change.
For a release adding tables supported by the existing initializer, run:

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml run --rm --no-deps migrate
```

Wait for a successful exit before replacing dependent services. The current
initializer calls `python -m app.uploads` and creates missing registered tables.
It does not alter existing columns or reverse schema changes. Releases requiring
those operations need their own migration procedure. Take the appropriate
database backup before schema changes.

### Replace the affected services

For an API-only change (Fathom ingestion requires the API-and-worker command below):

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml up -d --no-deps --no-build --wait --wait-timeout 90 api
```

For a release that also changes worker behavior or shared dependencies, use this
command instead:

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml up -d --no-deps --no-build --wait --wait-timeout 90 api worker
```

These commands assume the existing production Redis service is running.
`--no-deps` leaves Redis and the initializer untouched. `--no-build` uses the
image already built above. `--wait` checks the API health check; a worker without
a health check is checked for running state, not successful job execution.
[Compose up options](https://docs.docker.com/reference/cli/docker/compose/up/)
describe these flags.

## 4. Verify the release

```bash
docker compose -p clio-production -f compose.yaml -f compose.production.yaml ps
docker inspect --format '{{.Name}} {{.Config.Image}}' \
  clio-production-api-1 clio-production-worker-1
curl -i http://127.0.0.1:8001/health
curl -i https://clio-api.ourwebtesting.xyz/health
```

Confirm the intended service image tags, the production mapping
`127.0.0.1:8001->8000/tcp`, and `200 {"status":"ok"}` from both health requests.
The health endpoint does not establish that Clerk, PostgreSQL, B2, or the worker's
end-to-end workflow works. Exercise the changed feature as well.

For Fathom, an unsigned public probe is:

```bash
curl -i -X POST https://clio-api.ourwebtesting.xyz/integrations/fathom/webhook \
  -H 'Content-Type: application/json' \
  -d '{}'
```

Expected: `401 {"detail":"Invalid Fathom webhook signature"}`. This establishes
that the public route exists and a signing secret is configured; unsigned
requests do not produce a payload log. Trigger an actual Fathom delivery and
watch:

```bash
docker logs -f clio-production-api-1
```

A valid signed meeting receives `200` with `status`, `submission_id` and `run_id`
after durable commit, and logs `Fathom meeting accepted` with those IDs. In All
uploads, verify the recording moves from Importing to Saved and its transcription
reaches Ready. Download the original and final JSON/TXT; resend the event and
confirm the same IDs without duplicate work. Follow worker logs as well. The
operator confirmed the earlier logging receiver on 2026-12-22; the new ingestion
flow still needs live verification. No provider payload is stored in this guide.

Record the deployed commit, API/worker tags, migration outcome if applicable,
and feature-check results in your release notes.

## 5. Change environment values without rebuilding

Edit `.env`, keeping `CLIO_RELEASE` on the intended existing release. Clear any
shell override and validate, then force API recreation:

```bash
unset CLIO_RELEASE
docker compose -p clio-production -f compose.yaml -f compose.production.yaml config --quiet
docker compose -p clio-production -f compose.yaml -f compose.production.yaml up -d --no-deps --no-build --force-recreate --wait --wait-timeout 90 api
```

This is enough for a Fathom signing-secret change. Recreate the worker too for
Fathom API key, B2, MAI or other settings it consumes. Check its current image tag first: the selected
`CLIO_RELEASE` also determines the worker image if you include `worker` in the
command. A plain `restart` does not load changed Compose environment values.

## 6. Nginx routing

The existing HTTPS server block for `clio-api.ourwebtesting.xyz` forwards to
**host port 8001**. Its location block is:

```nginx
location / {
    proxy_pass http://127.0.0.1:8001;
    proxy_http_version 1.1;

    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    proxy_connect_timeout 60s;
    proxy_send_timeout 300s;
    proxy_read_timeout 300s;
}
```

The supplied server block also sets `client_max_body_size 500M` and has
Certbot-managed TLS settings. The Fathom receiver's separate default 10 MiB cap
still applies. Keep the full request path when forwarding to the API.
[Nginx proxy_pass documentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass)
explains URI forwarding.

After editing the active Nginx configuration:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

An image deployment on the same port requires no Nginx edit or reload.

## 7. Roll back application code

Use the exact previous API tag recorded in section 3. For example, when rolling
back from `release-003` to a retained `release-002`, save
`CLIO_RELEASE=release-002` in `.env`, then run:

```bash
unset CLIO_RELEASE
docker image inspect clio-backend:release-002 --format '{{.Id}}'
docker compose -p clio-production -f compose.yaml -f compose.production.yaml config --quiet
docker compose -p clio-production -f compose.yaml -f compose.production.yaml up -d --no-deps --no-build --pull never --wait --wait-timeout 90 api
```

Stop if the retained image is missing. Use your retained build/registry artifact
to restore that exact release; do not rebuild current source under the old tag.
If both API and worker were updated from the same previous tag, include `worker`
in the final command. If their previous tags differed, restore each service with
its own recorded tag using a per-command `CLIO_RELEASE` value.

Repeat the health and feature checks. Image rollback does not undo database
changes, restore earlier secret/configuration values, or remove already accepted
data. Restore compatible configuration separately and follow the release's
database recovery procedure when required. Normal deployment and rollback do
not need `docker compose down` or volume deletion.

## 8. Diagnose deployment problems

| Observation | Check |
| --- | --- |
| Development route works on 8000, public route returns 404 | Production on 8001 may still use an older image. Verify the production tag and deploy there. |
| Public webhook returns 401 for the unsigned probe | Expected. Test a genuine signed Fathom delivery next. |
| Actual Fathom delivery returns 401 | Check that the configured secret belongs to that webhook and the server clock is correct. |
| Webhook returns 503 with `Fathom webhook receiver is not configured` | Configure the production secret and recreate the API. |
| Public route returns 502/504 | Check Nginx's upstream, production API state, and logs. |
| `.env` tag edit has no effect | Clear an exported `CLIO_RELEASE`; verify both the selected project and files. |
| Worker still shows the previous tag after an API-only release | Expected until a release explicitly updates the worker. |

Useful commands that do not print environment credentials:

```bash
docker ps
docker logs --tail 100 clio-production-api-1
docker logs --tail 100 clio-production-worker-1
docker inspect clio-production-api-1 \
  --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}'
```

Historical payload logs can contain full meeting text and participant data. The
new receiver logs IDs only. Share only the entries needed for troubleshooting,
with private content removed.

## Appendix: recorded production override

The operator supplied this `/home/zeto/clio/clio-be/compose.production.yaml`.
It is recorded here for reference; this documentation change does not create or
modify the live server file. `!reset` and `!override` require a Compose version
supporting these tags; validate with `config --quiet` before deploying.
[Compose merge documentation](https://docs.docker.com/reference/compose-file/merge/)
describes them.

```yaml
x-logging: &logging
  driver: local
  options:
    max-size: "10m"
    max-file: "3"

x-release: &release
  image: clio-backend:${CLIO_RELEASE:?Set CLIO_RELEASE in .env}
  logging: *logging

services:
  migrate:
    <<: *release

  redis:
    logging: *logging

  api:
    <<: *release
    command:
      - uvicorn
      - app.main:app
      - --host
      - 0.0.0.0
      - --port
      - "8000"
    volumes: !reset []
    ports: !override
      - "127.0.0.1:8001:8000"

  worker:
    <<: *release
```

The `!override` on `ports` replaces the development host-port mapping. The
`!reset` on `volumes` removes the development source mount. API/worker/initializer
use the selected release image. The local log driver rotates files at the
configured size/count. Redis keeps the production project's existing named
volume during routine API/worker replacements.
