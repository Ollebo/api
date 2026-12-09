OPENAPI_SPEC = {
    "openapi": "3.0.3",
    "info": {
        "title": "Ollebo API",
        "version": "1.0.0",
        "description": "HTTP API for managing maps (orthophotos/geotiffs), missions and time-series events. Backed by PostGIS + NATS JetStream.",
    },
    "servers": [
        {"url": "/", "description": "Current host"},
    ],
    "tags": [
        {"name": "maps", "description": "Map (orthophoto) records stored in PostGIS"},
        {"name": "search", "description": "Postgres-backed search across maps"},
        {"name": "missions", "description": "Mission records"},
        {"name": "events", "description": "Time-series mission events"},
        {"name": "meta", "description": "Service health / liveness"},
    ],
    "paths": {
        "/version": {
            "get": {
                "tags": ["meta"],
                "summary": "Build version",
                "description": "Returns the running build's version (the commit SHA baked into the image at build time; `dev` for local builds).",
                "responses": {
                    "200": {
                        "description": "Version info",
                        "content": {"application/json": {"schema": {"type": "object", "properties": {"name": {"type": "string"}, "version": {"type": "string"}}}}},
                    }
                },
            },
        },
        "/": {
            "get": {
                "tags": ["meta"],
                "summary": "Liveness probe",
                "responses": {"200": {"description": "Service is up", "content": {"text/plain": {"schema": {"type": "string"}}}}},
            },
            "post": {
                "tags": ["meta"],
                "summary": "Echo / no-op POST",
                "responses": {"200": {"description": "OK"}},
            },
        },
        "/maps/": {
            "get": {
                "tags": ["maps"],
                "summary": "List maps",
                "description": "Visibility-filtered listing. Without a token, returns only rows where `access='public'`. With a valid `Authorization: Bearer <jwt>`, also returns rows whose `space_id` appears in the token's `groups` claim. Invalid or expired tokens return 401; missing tokens are treated as anonymous.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {
                        "description": "Array of map rows from PostGIS",
                        "content": {"application/json": {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Map"}}}},
                    },
                    "401": {"description": "Bearer token provided but verification failed."},
                },
            },
            "put": {
                "tags": ["maps"],
                "summary": "Create a map",
                "description": "Inserts a row into the `maps` PostGIS table and publishes the payload to NATS subject `maps`. Requires `X-Api-Key` matching the target space's `key` (from the `space` table). `space_id` is required in the body and must be a valid UUID. The server's `API_KEY` env var, if set, is accepted as an admin override.",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MapCreate"}}},
                },
                "responses": {
                    "200": {
                        "description": "Insert result.",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/WriteResult"}}},
                    },
                    "400": {"description": "Bad payload (missing/invalid body)."},
                    "401": {"description": "Missing or wrong `X-Api-Key` header."},
                    "500": {"description": "Database error."},
                },
            },
            "post": {
                "tags": ["maps"],
                "summary": "Update a map",
                "description": "Updates an existing map by `mapid` (UUID). If `action=='error'` only the action column is touched; otherwise mapdata/location/tilesURL are written. Requires `X-Api-Key` matching the `key` of the space that owns the existing map row (client-supplied `space_id` is ignored on this endpoint). The server's `API_KEY` env var, if set, is accepted as an admin override. Unknown or unauthorized mapids return 401 (not 404) to avoid leaking existence.",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MapUpdate"}}},
                },
                "responses": {
                    "200": {
                        "description": "Update result. `{\"error\":\"unknown mapid\"}` if no row matched.",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/WriteResult"}}},
                    },
                    "400": {"description": "Bad payload (missing `mapid`/`action`, or missing `mapData`/`tilesURL` on a non-error update)."},
                    "401": {"description": "Missing or wrong `X-Api-Key` header."},
                    "500": {"description": "Database error."},
                },
            },
        },
        "/search/": {
            "post": {
                "tags": ["search"],
                "summary": "Search maps",
                "description": "Postgres ILIKE search on `name` and `tags`, optionally bounded by `created_at` range. Returns only finished maps (`status = 'ready'`). Same visibility rules as `GET /maps/`: anonymous callers see only `access='public'` rows; a valid `Authorization: Bearer <jwt>` additionally unlocks private rows whose `space_id` is in the token's `groups` claim.",
                "security": [{"BearerAuth": []}, {}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SearchQuery"}}},
                },
                "responses": {
                    "200": {
                        "description": "Matching map rows",
                        "content": {"application/json": {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Map"}}}},
                    },
                    "401": {"description": "Bearer token provided but verification failed."},
                },
            }
        },
        "/search/v2": {
            "post": {
                "tags": ["search"],
                "summary": "Search maps (v2): scope, area, date-times, paging",
                "description": "Additive successor to `POST /search/` (which is unchanged). Returns an envelope `{items, total, next}`. `scope`: `mine` (spaces the caller belongs to), `public`, or `all`. `from`/`to` accept an ISO date (a calendar day in Europe/Stockholm, `to` inclusive), an ISO date-time with offset/`Z` (an exact instant) or a date-time without offset (Europe/Stockholm wall clock). `time_field` picks `captured` (when the images were taken, default) or `created`. Same visibility rules as `/search/`: anonymous callers see only public maps (coarse public tiles); a Keycloak JWT unlocks the spaces in its `groups` claim; a per-space API key unlocks that one space. Bad input returns 400.",
                "security": [{"BearerAuth": []}, {"ApiKeyAuth": []}, {}],
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SearchQueryV2"}}}},
                "responses": {
                    "200": {"description": "`{items: [...], total: int, next: int|null}`"},
                    "400": {"description": "Invalid parameter."},
                    "401": {"description": "Credential provided but invalid (bad JWT, unknown API key)."},
                },
            }
        },
        "/search/v2/series": {
            "post": {
                "tags": ["search"],
                "summary": "Maps covering the same area over time",
                "description": "Given `mapid` (or `bbox`/`near`), returns maps whose footprint overlaps the anchor by at least `min_overlap` (default 0.5, same material type), oldest first, plus `buckets` of per-day counts (Europe/Stockholm days) for a timeline. Same auth and visibility as `/search/v2`.",
                "security": [{"BearerAuth": []}, {"ApiKeyAuth": []}, {}],
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/SeriesQuery"}}}},
                "responses": {
                    "200": {"description": "`{items: [...], buckets: [{day, count}], total, anchor}`"},
                    "400": {"description": "Invalid parameter."},
                    "401": {"description": "Credential provided but invalid."},
                },
            }
        },
        "/missions/": {
            "get": {
                "tags": ["missions"],
                "summary": "List missions",
                "responses": {
                    "200": {
                        "description": "JSON-encoded array of mission rows",
                        "content": {"application/json": {"schema": {"type": "string"}}},
                    }
                },
            }
        },
        "/mission/{id}": {
            "parameters": [
                {"name": "id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}}
            ],
            "get": {
                "tags": ["missions"],
                "summary": "Get a mission by id",
                "responses": {
                    "200": {
                        "description": "JSON-encoded array containing the mission row (or empty)",
                        "content": {"application/json": {"schema": {"type": "string"}}},
                    }
                },
            },
        },
        "/mission/validate/{key}": {
            "parameters": [
                {"name": "key", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}}
            ],
            "get": {
                "tags": ["missions"],
                "summary": "Validate a mission key",
                "responses": {
                    "200": {
                        "description": "Key is valid; returns mission_id and name",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "404": {
                        "description": "Key is not valid",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            },
        },
        "/mission/{key}/hello": {
            "parameters": [
                {"name": "key", "in": "path", "required": True, "schema": {"type": "string"}, "description": "Mission key or id"}
            ],
            "get": {
                "tags": ["missions"],
                "summary": "Mission boot-time handshake",
                "description": "A mission pings this once on startup and gets back its identity, a freshly registered live-video stream endpoint, camera-feed and picture-upload URLs (3 quality tiers each), current stats, and the ingest URLs telling it where to send live data next. Pass ?device=<name> to label the video stream. Stats are maintained by a background scheduler and default to 0.",
                "responses": {
                    "200": {
                        "description": "Mission profile + ingest instructions",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MissionHello"}}},
                    },
                    "404": {
                        "description": "Mission not found",
                        "content": {"application/json": {"schema": {"type": "object", "properties": {"ok": {"type": "boolean"}, "error": {"type": "string"}}}}},
                    },
                },
            },
            "post": {
                "tags": ["missions"],
                "summary": "Mission boot-time handshake (POST)",
                "description": "Identical to GET; accepted so missions can ping with either method.",
                "responses": {
                    "200": {
                        "description": "Mission profile + ingest instructions",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MissionHello"}}},
                    },
                    "404": {"description": "Mission not found"},
                },
            },
        },
        "/event/{mission_id}": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}}
            ],
            "put": {
                "tags": ["events"],
                "summary": "Append a mission event",
                "description": "Persists a row into the `mission_data` hypertable (keyed by the mission's canonical id) and publishes to NATS. Public missions publish to `events.public.<id>`; private missions to `events.private.<space_id>.<id>`. `mission_id` may be the mission key or its id.",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Event"}}},
                },
                "responses": {
                    "200": {
                        "description": "Insert result",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/WriteResult"}}},
                    },
                    "404": {"description": "Mission not found"},
                },
            },
        },
        "/mission/{key}/picture/{picture_id}": {
            "parameters": [
                {"name": "key", "in": "path", "required": True, "schema": {"type": "string"}, "description": "Mission key or id"},
                {"name": "picture_id", "in": "path", "required": True, "schema": {"type": "string"}, "description": "The picture_id announced by the phase-1 `picture` event"},
            ],
            "get": {
                "tags": ["events"],
                "summary": "Retrieve picture bytes",
                "description": "Streams back the stored image bytes for a picture (uploaded via PUT). Served from object storage through the API, so it works regardless of bucket ACL.",
                "responses": {
                    "200": {"description": "The image", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}},
                    "404": {"description": "Mission or picture not found"},
                    "500": {"description": "Storage error"},
                },
            },
            "put": {
                "tags": ["events"],
                "summary": "Upload picture bytes (phase 2)",
                "description": "Phase 2 of the two-phase picture flow: uploads the raw image bytes for a `picture` event announced earlier (possibly much later — drones with poor connectivity upload when they can). The bytes are stored in object storage; the matching `mission_data` row is flipped to `status: uploaded` with its `img` set to the stored URL, and a `picture`/`uploaded` frame is re-published to live SSE subscribers. If no pending row exists yet, a new uploaded picture row is created. Body is the raw image (e.g. `image/jpeg`), not JSON.",
                "requestBody": {
                    "required": True,
                    "content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}, "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
                },
                "responses": {
                    "200": {"description": "Stored", "content": {"application/json": {"schema": {"type": "object", "properties": {"data": {"type": "string"}, "url": {"type": "string"}}}}}},
                    "400": {"description": "Empty body"},
                    "404": {"description": "Mission not found"},
                    "500": {"description": "Storage or DB error"},
                },
            },
        },
        "/event/{mission_id}/recent": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string"}, "description": "Mission key or id"},
                {"name": "minutes", "in": "query", "required": False, "schema": {"type": "integer", "default": 15, "minimum": 1, "maximum": 60}},
            ],
            "get": {
                "tags": ["events"],
                "summary": "Recent mission events",
                "description": "Returns recent `mission_data` rows. Public missions are open; a private mission requires a Bearer JWT whose `groups` contains the mission's `space_id`.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "Recent events", "content": {"application/json": {"schema": {"type": "array", "items": {"type": "object"}}}}},
                    "401": {"description": "Malformed/invalid token"},
                    "403": {"description": "Token lacks the mission's space_id (or private mission, no token)"},
                    "404": {"description": "Mission not found"},
                },
            },
        },
        "/event/{mission_id}/stream": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string"}, "description": "Mission key or id"},
            ],
            "get": {
                "tags": ["events"],
                "summary": "Live mission event stream (SSE)",
                "description": "Server-Sent Events stream: `backfill` frames (last 15 min from Postgres), then `ready`, then `live` frames tailed from NATS. Public missions are open; a private mission requires a Bearer JWT whose `groups` contains the mission's `space_id`.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "text/event-stream", "content": {"text/event-stream": {"schema": {"type": "string"}}}},
                    "401": {"description": "Malformed/invalid token"},
                    "403": {"description": "Token lacks the mission's space_id (or private mission, no token)"},
                    "404": {"description": "Mission not found"},
                },
            },
        },
        "/v2/missions": {
            "parameters": [
                {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000}},
                {"name": "offset", "in": "query", "required": False, "schema": {"type": "integer", "default": 0, "minimum": 0}},
            ],
            "get": {
                "tags": ["missions"],
                "summary": "List missions the caller may see (scoped)",
                "description": "Public missions, plus the missions of every space in the Bearer JWT's `groups`. Never returns the mission `key` or any ingest/video credentials. `space_id` is only present for missions in the caller's own spaces. Prefer this to the legacy unscoped `GET /missions/`.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "Page of missions", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MissionPage"}}}},
                    "400": {"description": "Bad paging parameter"},
                    "401": {"description": "Malformed/invalid token"},
                },
            },
        },
        "/v2/missions/{mission_id}": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}, "description": "Mission id (not the key)"},
            ],
            "get": {
                "tags": ["missions"],
                "summary": "One mission (scoped)",
                "description": "404 both when the mission does not exist and when the caller may not see it.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "Mission", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Mission"}}}},
                    "401": {"description": "Malformed/invalid token"},
                    "404": {"description": "Not found or not visible"},
                },
            },
        },
        "/v2/missions/{mission_id}/events": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}},
                {"name": "from", "in": "query", "required": False, "schema": {"type": "string", "format": "date-time"}, "description": "ISO-8601; no offset means UTC. Default: `to` minus 60 minutes."},
                {"name": "to", "in": "query", "required": False, "schema": {"type": "string", "format": "date-time"}, "description": "ISO-8601, exclusive; default now. Range is limited to 31 days."},
                {"name": "type", "in": "query", "required": False, "schema": {"type": "string", "maxLength": 64}, "description": "e.g. location, measurement, picture, alert"},
                {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000}},
                {"name": "offset", "in": "query", "required": False, "schema": {"type": "integer", "default": 0, "minimum": 0}},
            ],
            "get": {
                "tags": ["events"],
                "summary": "Mission event history (scoped)",
                "description": "`mission_data` rows between `from` and `to`, oldest first. Public missions are open; a private mission requires a Bearer JWT whose `groups` contains its `space_id`. Complements `/event/{mission_id}/recent`, which is capped at 60 minutes.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "`{items, next, from, to}`; `next` is the next offset or null", "content": {"application/json": {"schema": {"type": "object"}}}},
                    "400": {"description": "Bad time range, type or paging parameter"},
                    "401": {"description": "Malformed/invalid token"},
                    "404": {"description": "Not found or not visible"},
                },
            },
        },
        "/v2/missions/{mission_id}/pictures": {
            "parameters": [
                {"name": "mission_id", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}},
                {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000}},
                {"name": "offset", "in": "query", "required": False, "schema": {"type": "integer", "default": 0, "minimum": 0}},
            ],
            "get": {
                "tags": ["missions"],
                "summary": "Picture events of a mission (members only)",
                "description": "Newest first, last 31 days. Raw drone photos are never public, so this requires membership of the mission's space even for a public mission. Each item has a `download` path for the bytes (`GET /mission/{id}/picture/{picture_id}`); the stored object URL is never returned.",
                "security": [{"BearerAuth": []}],
                "responses": {
                    "200": {"description": "`{items, next}`", "content": {"application/json": {"schema": {"type": "object"}}}},
                    "401": {"description": "No token"},
                    "404": {"description": "Not found, or caller is not a member"},
                },
            },
        },
        "/v2/maps/{mapid}": {
            "parameters": [
                {"name": "mapid", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}},
            ],
            "get": {
                "tags": ["maps"],
                "summary": "One map (scoped)",
                "description": "Same visibility and public rewrite as `GET /maps/`: members get the full row, everyone else only a publicly published map with its coarse public `tilesurl` and private fields removed.",
                "security": [{"BearerAuth": []}, {}],
                "responses": {
                    "200": {"description": "Map row", "content": {"application/json": {"schema": {"type": "object"}}}},
                    "401": {"description": "Malformed/invalid token"},
                    "404": {"description": "Not found or not visible"},
                },
            },
        },
        "/event/public/stream": {
            "get": {
                "tags": ["events"],
                "summary": "Live stream of ALL public missions (SSE)",
                "description": "Server-Sent Events firehose of every public mission (NATS `events.public.>`). No auth. Live-only (no backfill): `ready` then `live` frames. Each `live` frame's data is `{\"timestamp\", \"mission_id\", \"payload\"}` so consumers can tell which mission each event belongs to.",
                "responses": {
                    "200": {"description": "text/event-stream", "content": {"text/event-stream": {"schema": {"type": "string"}}}},
                },
            },
        },
    },
    "components": {
        "securitySchemes": {
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-Api-Key",
                "description": "Per-space API key from `space.key`. On `POST /search/v2*` it grants read access to that space (plus public maps); the admin override is not accepted there. On PUT, must match the key of the space named in the request body. On POST, must match the key of the space that owns the target `mapid`. The server's `API_KEY` env var, when set, is accepted as an admin override.",
            },
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": "Keycloak JWT verified via JWKS (RS256/ES256). The `groups` claim must contain the caller's Keycloak group ids, which equal `space.id` UUIDs (`groups: [<space-uuid>, ...]`; non-UUID entries are ignored). Used on read endpoints (`GET /maps/`, `POST /search/`, and private-mission event reads `GET /event/{id}/recent` and `/stream`) to unlock rows/streams whose `space_id` is in `groups`. Without a token, only public maps/missions are returned.",
            },
        },
        "schemas": {
            "Mission": {
                "type": "object",
                "description": "Reader view of a mission. Never includes `key` or video/ingest credentials.",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string"},
                    "space_id": {"type": "string", "format": "uuid", "description": "Only present for members of the owning space."},
                    "is_public": {"type": "boolean"},
                    "tags": {"type": "string"},
                    "number_of_events": {"type": "integer"},
                    "number_of_pictures": {"type": "integer"},
                    "created_at": {"type": "string"},
                    "updated_at": {"type": "string"},
                    "stats_updated_at": {"type": "string", "nullable": True},
                },
            },
            "MissionPage": {
                "type": "object",
                "properties": {
                    "items": {"type": "array", "items": {"$ref": "#/components/schemas/Mission"}},
                    "next": {"type": "integer", "nullable": True, "description": "Next offset, or null on the last page."},
                },
            },
            "MapCreate": {
                "type": "object",
                "properties": {
                    "creator_id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string", "example": "sthlm-orthophoto"},
                    "tags": {"type": "array", "items": {"type": "string"}, "example": ["test", "alpha"]},
                    "status": {"type": "string", "example": "unprocessed"},
                    "space_id": {"type": "string", "format": "uuid"},
                    "asset_id": {"type": "string", "format": "uuid"},
                    "access": {"type": "string", "example": "private"},
                    "originFile": {"type": "string"},
                    "mapid": {"type": "string"},
                    "accessid": {"type": "string"},
                    "action": {"type": "string"},
                    "location": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "[lon, lat]",
                        "example": [18.0686, 59.3293],
                    },
                },
            },
            "MapUpdate": {
                "type": "object",
                "required": ["mapid", "action"],
                "properties": {
                    "mapid": {"type": "string", "format": "uuid", "description": "UUID of the map row to update (`maps.mapid`)."},
                    "action": {"type": "string", "example": "ready", "description": "`ready`/`partial` for successful runs; `error` if the worker failed (only the action column is updated in that case)."},
                    "mapData": {
                        "type": "object",
                        "description": "Required when `action != 'error'`.",
                        "properties": {
                            "location": {
                                "type": "object",
                                "properties": {
                                    "coordinates": {"type": "array", "items": {"type": "number"}, "example": [18.0686, 59.3293]}
                                },
                            }
                        },
                    },
                    "tilesURL": {"type": "string", "format": "uri", "description": "Required when `action != 'error'`."},
                },
            },
            "Map": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "creator_id": {"type": "string", "format": "uuid"},
                    "space_id": {"type": "string", "format": "uuid"},
                    "asset_id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string"},
                    "tags": {"type": "string", "description": "Postgres array text, e.g. `{a,b}`"},
                    "status": {"type": "string"},
                    "access": {"type": "string"},
                    "location": {"type": "string", "description": "PostGIS WKB hex"},
                    "geometry": {"type": "string", "description": "GeoJSON Point (only on /search/)"},
                    "created_at": {"type": "string", "format": "date"},
                    "updated_at": {"type": "string", "format": "date"},
                },
            },
            "SearchQuery": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "example": "sthlm"},
                    "tags": {"type": "string", "example": "alpha"},
                    "fromdate": {"type": "string", "format": "date-time"},
                    "todate": {"type": "string", "format": "date-time"},
                },
            },
            "SearchQueryV2": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "Matches name or tags (substring, case-insensitive)."},
                    "name": {"type": "string"},
                    "tags": {"type": "string"},
                    "scope": {"type": "string", "enum": ["all", "mine", "public"], "default": "all"},
                    "space_ids": {"type": "array", "maxItems": 50, "items": {"type": "string", "format": "uuid"}, "description": "Only with scope=mine: narrow to these spaces. Intersected with the caller's own spaces, so it can never widen access."},
                    "from": {"type": "string", "example": "2026-12-01 or 2026-12-01T06:30:00+01:00"},
                    "to": {"type": "string", "example": "2026-12-08"},
                    "time_field": {"type": "string", "enum": ["captured", "created"], "default": "captured"},
                    "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[west, south, east, north] WGS84"},
                    "near": {"type": "object", "properties": {"lon": {"type": "number"}, "lat": {"type": "number"}, "radius_m": {"type": "number"}}},
                    "material_type": {"type": "string", "example": "orthophoto"},
                    "min_quality": {"type": "integer", "minimum": 0, "maximum": 100},
                    "order": {"type": "string", "enum": ["captured_desc", "captured_asc", "relevance", "quality"], "default": "captured_desc"},
                    "limit": {"type": "integer", "default": 100, "maximum": 500},
                    "offset": {"type": "integer", "default": 0},
                },
            },
            "SeriesQuery": {
                "type": "object",
                "properties": {
                    "mapid": {"type": "string", "format": "uuid"},
                    "bbox": {"type": "array", "items": {"type": "number"}},
                    "near": {"type": "object"},
                    "min_overlap": {"type": "number", "default": 0.5},
                    "same_material": {"type": "boolean", "default": True},
                    "scope": {"type": "string", "enum": ["all", "mine", "public"], "default": "all"},
                    "space_ids": {"type": "array", "maxItems": 50, "items": {"type": "string", "format": "uuid"}, "description": "Only with scope=mine: narrow to these spaces. Intersected with the caller's own spaces, so it can never widen access."},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                    "time_field": {"type": "string", "enum": ["captured", "created"]},
                    "limit": {"type": "integer", "default": 500},
                },
            },
            "Event": {
                "type": "object",
                "description": (
                    "A single mission event (e.g. one drone reading). Mapped "
                    "columns are stored in the `mission_data` hypertable and replayed in "
                    "`backfill`/`recent`; the FULL body is echoed back verbatim as the "
                    "`payload` of every `live` SSE frame, so custom keys inside `jsonData` "
                    "(and any extra top-level keys) round-trip to live subscribers.\n\n"
                    "The `type` field selects the event kind. Canonical types:\n"
                    "- `location` (alias `telemetry`): GPS position in `geopoint`/`x`/`y`/`z`.\n"
                    "- `measurement` (alias `temperature`): a generic sensor value in `data` "
                    "with `jsonData.{kind,unit}` (e.g. temperature/humidity/solar); the "
                    "temperature kind also fills `temp`/`humidity`.\n"
                    "- `picture`: phase 1 of a two-phase photo — carries `jsonData.picture_id` "
                    "and `jsonData.status` (defaults to `pending`); the image bytes are "
                    "uploaded later to `PUT /mission/{key}/picture/{picture_id}`, which flips "
                    "the row to `uploaded` and sets `img` to the stored URL.\n"
                    "- `alert`: a detection, with `jsonData.{kind,severity,message}`.\n\n"
                    "Unknown types are stored and logged, not rejected."
                ),
                "required": ["type"],
                "properties": {
                    "type": {"type": "string", "enum": ["location", "measurement", "picture", "alert", "telemetry", "temperature"], "example": "measurement", "description": "Event kind (see schema description). Legacy aliases `telemetry`/`temperature` are accepted."},
                    "temp": {"type": "number", "description": "Temperature; stored as `temperature`."},
                    "humidity": {"type": "number"},
                    "geopoint": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 2,
                        "maxItems": 2,
                        "example": [18.0686, 59.3293],
                        "description": "[longitude, latitude] (PostGIS order). Stored as a geography POINT.",
                    },
                    "img": {"type": "string", "description": "Image URL/reference for this sample."},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number", "description": "Free numeric axis; commonly altitude."},
                    "data": {"type": "number", "description": "Generic numeric measurement."},
                    "jsonData": {"type": "object", "description": "Arbitrary structured payload; persisted to the `jsondata` column and returned in backfill/recent/live."},
                    "device": {"type": "string", "example": "drone-01"},
                    "deviceJson": {"type": "object", "description": "Arbitrary device metadata; persisted to `devicejson`."},
                },
            },
            "MissionHello": {
                "type": "object",
                "description": "Boot-time handshake response for a mission. Media URLs and stats come from the `missions` row; `ingest` is derived from the request host and tells the mission where to send live data.",
                "properties": {
                    "ok": {"type": "boolean"},
                    "mission_id": {"type": "string", "format": "uuid", "description": "Canonical mission id (use this for ingest even if you pinged with the key)."},
                    "name": {"type": "string"},
                    "is_public": {"type": "boolean"},
                    "video": {
                        "type": "object",
                        "nullable": True,
                        "description": (
                            "A live video stream registered with ollebo-video for this boot. "
                            "`publish` carries the RTSP endpoint and its one-time password; "
                            "`playback` the HLS/WebRTC URLs viewers use. Null when the video "
                            "service is not configured or is unreachable — video is additive, "
                            "so the rest of the handshake is unaffected."
                        ),
                        "properties": {
                            "stream_id": {"type": "string", "format": "uuid"},
                            "publish": {
                                "type": "object",
                                "properties": {
                                    "rtsps_url": {"type": "string"},
                                    "rtsp_url": {"type": "string"},
                                    "username": {"type": "string"},
                                    "password": {"type": "string"},
                                },
                            },
                            "playback": {
                                "type": "object",
                                "properties": {
                                    "hls": {"type": "string"},
                                    "webrtc": {"type": "string"},
                                },
                            },
                            "archive": {
                                "type": "object",
                                "properties": {"vod": {"type": "string"}},
                            },
                        },
                    },
                    "camera": {
                        "type": "object",
                        "description": "Legacy static camera URLs per quality tier (null until set). Superseded by `video`.",
                        "properties": {
                            "low": {"type": "string", "nullable": True},
                            "medium": {"type": "string", "nullable": True},
                            "high": {"type": "string", "nullable": True},
                        },
                    },
                    "pictures": {
                        "type": "object",
                        "description": "Picture upload endpoint URLs per quality tier (null until set).",
                        "properties": {
                            "low": {"type": "string", "nullable": True},
                            "medium": {"type": "string", "nullable": True},
                            "high": {"type": "string", "nullable": True},
                        },
                    },
                    "stats": {
                        "type": "object",
                        "description": "Scheduler-maintained counters.",
                        "properties": {
                            "events": {"type": "integer"},
                            "pictures": {"type": "integer"},
                            "updated_at": {"type": "string", "format": "date-time", "nullable": True},
                        },
                    },
                    "ingest": {
                        "type": "object",
                        "description": "Where the mission sends live data next.",
                        "properties": {
                            "event_url": {"type": "string", "format": "uri", "description": "PUT telemetry events here (Event schema)."},
                            "event_method": {"type": "string", "example": "PUT"},
                            "stream_url": {"type": "string", "format": "uri", "description": "SSE live event stream."},
                            "recent_url": {"type": "string", "format": "uri", "description": "Recent events (last 15 min)."},
                        },
                    },
                },
            },
            "WriteResult": {
                "oneOf": [
                    {"type": "object", "properties": {"data": {"type": "string"}, "id": {"type": "string"}}},
                    {"type": "object", "properties": {"error": {"type": "string"}}},
                ]
            },
        }
    },
}
