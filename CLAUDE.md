# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Python/Flask HTTP API for `ollebo.com` that manages drone-style "maps" (orthophotos/geotiffs), "missions", and time-series "events". The same `code/` tree is built into two deployment shapes:

- **Local / Kubernetes**: Flask app served by `code/start.py` (entry script `code/start.sh`, port 8080). Built from `Dockerfile`.
- **AWS Lambda**: `code/lambda_function.py:handler` invoked via API Gateway; runs under `awslambdaric`. Built from `Dockerfile_aws` and pushed to ECR by `deploy.sh`.

`lambda_function.handler` is a thin shim that adapts the API Gateway event shape into a fake `request` dict and reuses `maps.maps()` — so the business logic in `code/` is shared between both runtimes.

## Backends

Only two backends are used:

- **PostGIS / Postgres** (`code/db/postgis.py`) — primary store for `maps`, `missions`, and the `mission_data` event table. Geometry is stored as `geography(POINT)` using `ST_MakePoint` / `ST_AsGeoJSON`. Map search (`/search/`) is also served from Postgres (ILIKE on `name` / `ANY(tags)` / `created_at` range).
- **NATS JetStream** (`code/db/natsQue.py`) — event bus. `addToNats(subject, payload)` publishes to JetStream. Used opportunistically by `/maps/` (PUT) and `/event/<mission_id>` (PUT); publish failures are logged but do not fail the request.

The PostGIS module opens a single module-level `conn` at import time and `sys.exit()`s if the connection fails — importing `db/postgis.py` has side effects.

## Postgres schema lives in the `dw` repo — not here

**Every Postgres schema change (new table, column, index, migration, extension) must land in the sibling `dw` repo at `../dw`. This repo does not own the production schema.**

- Canonical schema: `../dw/db/tables/*.sql` (e.g. `asset.sql` defines `missions` and the `mission_data` TimescaleDB hypertable that the api reads/writes).
- Migrations: `../dw/db/migrations/NNN_*.sql` (numbered; add the next free number).
- Apply locally with `pnpm run db-init` / `pnpm run db-reset` from the `dw` repo (see `dw/CLAUDE.md`).
- Production Postgres is provisioned and updated through the `dw` deploy chain. Changing schema only in this repo will work locally and silently diverge in prod.

`code/db/init.sql` in **this** repo exists *only* to seed the local `docker-compose` Postgres container (`docker-compose.yaml` mounts it at `/docker-entrypoint-initdb.d/00-init.sql`). It is a **dev-only convenience** and is allowed to drift from prod shape; do not treat it as the source of truth. When you change `dw`'s schema, mirror the change into `code/db/init.sql` *only* if local-compose dev would otherwise break. If `code/db/postgis.py` starts depending on a new column, the new column belongs in `dw` first.

## Common commands

```bash
# Local dev (docker-compose); requires an external docker network named "base"
docker network create base       # one-time
docker-compose build
docker-compose up                # serves API at localhost:8888 -> container 8080
docker compose run api /bin/bash # shell inside the container

# Deploy the Lambda image to ECR (eu-north-1)
./deploy.sh                      # uses Dockerfile (NOT Dockerfile_aws); see "Gotchas"
```

There is no test runner, linter, or formatter wired up. The `test/` directory only contains sample input (`test/maps`), not executable tests. CI (`.github/workflows/docker-image.yml`) only builds the Docker image, pushes to GitHub Container Registry (`ghcr.io/ollebo/api`, never Docker Hub), and on pushes to main templates `chart/` into the `Ollebo/manifests` repo, and notifies Slack — no test or lint step runs.

## Architecture

### Request routing (Flask path)
`code/start.py` is the Flask app and only has five routes:

- `PUT/POST/GET /maps/` → `maps.maps(payload, request)` (create / update / list-or-geo-search)
- `POST /search/` → `maps.mapsSearch(payload)` (Postgres ILIKE / tag filter). Legacy: keep its request/response shape (bare array, `{error}` with 200) stable.
- `PATCH /models/<modelid>` is how a conversion worker reports on a 3D model: `action` is `processing`, `ready` or `failed` (old names `makingModel`/`error` still work), plus the optional 3D fields `kind`, `entryFile`, `version`, `sourceFormat`, `origin {lon, lat, height}`, `heading`, `scale`, `sourceCrs`, `heightRef`, `footprint` (GeoJSON Polygon) and `error`. Parsing and checks are in `code/model_fields.py` (pure, testable); the columns come from dw migration 035. Every saved report is also published on NATS `models.status.<space>.<modelid>` (stream `model_status`), and `GET /models/stream` (SSE) forwards those to members of the space only. Conversion jobs use stream `model_jobs` (`models.convert.<family>`, `models.failed`). 3D models are never public. Tests: `python3 test/test_model_fields.py`.
- `POST /search/v2` and `POST /search/v2/series` → `maps.mapsSearchV2/mapsSeriesV2` (scope mine/public/all, bbox/near, ISO date-times, paging, same-area time series). Parsing and SQL building live in `code/search_v2.py` (pure, testable); auth in `code/search_auth.py` (Keycloak JWT **or** per-space API key via `X-Api-Key`/`Bearer <key>`; the admin `API_KEY` is not accepted). Needs dw migration 033 (`footprint`, `captured_at`). Tests: `python3 test/test_search_v2.py`.
- `GET /v2/missions`, `/v2/missions/<id>`, `/v2/missions/<id>/events` (time-range history), `/v2/missions/<id>/pictures` (members only) and `GET /v2/maps/<id>` → **space-scoped reads** for the MCP server and dashboards: optional Keycloak JWT, public rows plus the caller's `groups` spaces, 404 for "not yours", never returns the mission `key`. Parsing, paging and the visibility rule are pure code in `code/mission_read.py`; SQL in `db/postgis.py` (`listMissionsScoped`, `getMissionScoped`, `getEventsRange`, `listPictureEvents`, `getMapScoped`). Tests: `python3 test/test_mission_read.py`. New clients use these, not the legacy routes below.
- `GET/POST/PUT /missions/` and `/mission/<id>` → `missions.py`. **Legacy, unauthenticated and unscoped**: `GET /missions/` returns every mission (including `key`) across all spaces and `GET /mission/<id>` builds its SQL by string concatenation. Do not build on them; keep only for existing callers until they move to `/v2/...`.
- `PUT /event/<mission_id>` → `event.event(...)` which calls `addEvent` (Postgres `mission_data`) and publishes to NATS `events`

`maps.py:maps()` dispatches on HTTP method: `PUT` inserts via `db.postgis.addDataDb` and publishes to NATS `maps`, `POST` updates via `updateMapDataDb` (requires `mapKey`), `GET` either dumps all maps or runs a PostGIS distance query (`getDataDbMaps` / `getDataDbMapsPoints`).

### Configuration
Everything is via env vars, read with `os.environ.get(..., <default>)`. Key ones (see `docker-compose.yaml` and `chart/templates/api.yaml` for the canonical sets):

- `POSTGRES_DB / POSTGRES_HOST / POSTGRES_USER / POSTGRES_PASSWORD` — PostGIS
- `NATS` — NATS server URL (e.g. `nats://nats:4222`)

`config.yaml` at the repo root is Lambda metadata (function name, runtime, region) — not application config.

## Gotchas

- **Two Dockerfiles, deploy.sh uses the wrong one.** `deploy.sh` runs `docker build -t api .` which picks up the plain `Dockerfile` (Flask entrypoint), not `Dockerfile_aws` (Lambda runtime client). If you push to ECR for Lambda, build `Dockerfile_aws` explicitly: `docker build -f Dockerfile_aws -t api .`.
- **`docker-compose.yaml` only starts `api` + `nats`.** Postgres is expected on the external `base` network — `docker network create base` first, and bring Postgres up separately (it lives in a sibling repo).
- **Import-time side effects.** `db/postgis.py` opens a connection at import time and exits the process on failure. Don't import it in tooling that shouldn't touch the live DB.
- **Stale / unused trees.** `code_old/` and `old/` are previous iterations kept on disk; ignore them. `Pipfile` pins Python 3.7 but the actual containers use 3.9 (`Dockerfile`) or 3.12 (`Dockerfile_aws`) — `requirements.txt` is the source of truth for dependencies.
- **CI deploys via a separate manifests repo.** The GitHub Action templates `chart/` into `Ollebo/manifests` and pushes — the cluster picks up the new image from that repo, not directly from this one.
- **README quickstart is out of date** (refers to a "fins" folder workflow and old Meilisearch/Mongo backends); prefer the commands above.

## Spridningstillstånd (mandatory for any map/imagery work)

All map data handling follows Ollebo's spreading policy (LMFS 2016:1). The full rules are in `map-maker/docs/spridningstillstand.md` (local copy: `~/projects/ollebo/docs/spridningstillstand.md`). Read it before changing rendering, tiles, storage, sharing, export, thumbnails or anything that serves map data.

In short: high-res material (finer than 0.5 m) is visible only to members of the owning space. Anything public or external gets the coarse public version: resampled to 0.6 m in EPSG:3006, with maxzoom from the northernmost latitude. If unsure, keep it private and create a `compliance_review` row.

Never:
- publish or share externally anything finer than 0.5 m without a registered permit;
- publish DSM/DTM, point clouds, 3D, raw images, oblique images, video or detections;
- make a dataset public by only changing access/ACL (going public = a new coarse render);
- expose originals or high-res COGs/tiles via a public URL, cache or API;
- assume an area exemption (LMFS 2 kap. 3 §) applies without human review;
- remove or bypass audit logging (`publication_audit`), resolution checks or maxzoom gates.
