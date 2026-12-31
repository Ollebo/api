-- LOCAL DEV ONLY — seeds the docker-compose Postgres container.
-- Canonical production schema lives in the dw repo at ../dw/db/tables/*.sql
-- (with numbered migrations in ../dw/db/migrations/). Any schema change that
-- must land in prod has to go through that repo's deploy chain; this file is
-- allowed to drift and exists purely so `docker-compose up` works.
-- See CLAUDE.md ("Postgres schema lives in the dw repo") for the full rule.

CREATE EXTENSION IF NOT EXISTS postgis;

-- Minimal stand-in for the canonical `space` table in `../dw/db/tables/asset.sql`.
-- Only the columns the api's auth path reads are present (id, key) plus `name`
-- for readability. If `code/auth.py` or `code/db/postgis.py` starts depending
-- on more columns, add them to dw first, then mirror here.
CREATE TABLE IF NOT EXISTS space (
    id   UUID PRIMARY KEY,
    key  VARCHAR(255),
    name VARCHAR(250)
);

INSERT INTO space (id, key, name)
VALUES ('686eaeeb-383b-44d7-9754-4b2e7c0c11c7', 'dev-key', 'dev')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS maps (
    id          SERIAL PRIMARY KEY,
    creator_id  UUID,
    space_id    UUID,
    asset_id    UUID,
    name        VARCHAR(250),
    tags        TEXT[],
    status      VARCHAR(250),
    access      VARCHAR(250),
    originFile  VARCHAR(250),
    mapid       VARCHAR(250),
    accessid    VARCHAR(250),
    action      VARCHAR(250),
    location    geography(POINT),
    area        geography(LINESTRING),
    mapdata     JSONB,
    tilesurl    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Demo rows so anonymous vs JWT'd GET/search can be exercised end-to-end.
INSERT INTO maps (creator_id, space_id, asset_id, name, tags, status, access, mapid, location)
VALUES
 ('00000000-0000-0000-0000-000000000001',
  '11111111-1111-1111-1111-111111111111',
  '00000000-0000-0000-0000-000000000000',
  'public-demo', ARRAY['demo','public'], 'ready', 'public',
  'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
  ST_SetSRID(ST_MakePoint(18.0686, 59.3293), 4326)::geography),
 ('00000000-0000-0000-0000-000000000001',
  '22222222-2222-2222-2222-222222222222',
  '00000000-0000-0000-0000-000000000000',
  'private-demo', ARRAY['demo','private'], 'ready', 'private',
  'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
  ST_SetSRID(ST_MakePoint(18.0686, 59.3293), 4326)::geography)
ON CONFLICT DO NOTHING;

-- 3D models (glb/gltf/obj). Mirrors the canonical `model` table owned by dw
-- (../dw/db/tables/model.sql); the worker PATCHes /models/<id> to flip status
-- and store the copied file's path in `originfile`.
CREATE TABLE IF NOT EXISTS model (
    id          SERIAL PRIMARY KEY,
    creator_id  UUID,
    space_id    UUID,
    asset_id    UUID,
    name        VARCHAR(250),
    tags        VARCHAR(250),
    status      VARCHAR(20) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'processing', 'ready', 'failed')),
    access      VARCHAR(20),
    originfile  VARCHAR(500),
    modelid     UUID UNIQUE,
    type        VARCHAR(50),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- 3D fields, mirror of ../dw/db/migrations/035_model_3d.sql
    source_format VARCHAR(20),
    kind          VARCHAR(20) CHECK (kind IN ('glb', 'tileset')),
    entry_file    VARCHAR(500),
    version       INT,
    origin_lon    DOUBLE PRECISION,
    origin_lat    DOUBLE PRECISION,
    origin_height DOUBLE PRECISION,
    heading       DOUBLE PRECISION,
    scale         DOUBLE PRECISION,
    source_crs    VARCHAR(100),
    height_ref    VARCHAR(50),
    footprint     GEOGRAPHY (POLYGON, 4326),
    error         TEXT
);

-- `key` is the mission's write/lookup secret; `is_public` drives read
-- visibility (mirrors the canonical `missions` table in ../dw/db/tables/asset.sql).
-- `is_private` is kept for parity with dw but no longer read by the api.
CREATE TABLE IF NOT EXISTS missions (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        VARCHAR(250),
    status      VARCHAR(250),
    space_id    UUID,
    key         UUID,
    is_private  BOOLEAN,
    is_public   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Media URLs + stats returned by the /mission/<key>/hello handshake
    -- (mirrors ../dw migration 013). Stats are scheduler-maintained.
    camera_stream_low_url     VARCHAR(255),
    camera_stream_medium_url  VARCHAR(255),
    camera_stream_high_url    VARCHAR(255),
    picture_upload_low_url     VARCHAR(255),
    picture_upload_medium_url  VARCHAR(255),
    picture_upload_high_url    VARCHAR(255),
    number_of_events   INTEGER NOT NULL DEFAULT 0,
    number_of_pictures INTEGER NOT NULL DEFAULT 0,
    stats_updated_at   TIMESTAMP
);

-- Demo missions so public (no auth) vs private (JWT group must contain space_id)
-- event retrieval can be exercised end-to-end. Space ids match the maps demo rows.
INSERT INTO missions (id, name, status, space_id, key, is_public,
  camera_stream_low_url, camera_stream_medium_url, camera_stream_high_url,
  picture_upload_low_url, picture_upload_medium_url, picture_upload_high_url,
  number_of_events, number_of_pictures, stats_updated_at)
VALUES
 ('cccccccc-cccc-cccc-cccc-cccccccccccc', 'public-mission', 'ready',
  '11111111-1111-1111-1111-111111111111',
  'dddddddd-dddd-dddd-dddd-dddddddddddd', true,
  'https://media.ollebo.com/public-mission/camera/low.m3u8',
  'https://media.ollebo.com/public-mission/camera/medium.m3u8',
  'https://media.ollebo.com/public-mission/camera/high.m3u8',
  'https://media.ollebo.com/public-mission/pictures/low',
  'https://media.ollebo.com/public-mission/pictures/medium',
  'https://media.ollebo.com/public-mission/pictures/high',
  42, 7, now()),
 ('eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee', 'private-mission', 'ready',
  '22222222-2222-2222-2222-222222222222',
  'ffffffff-ffff-ffff-ffff-ffffffffffff', false,
  NULL, NULL, NULL, NULL, NULL, NULL, 0, 0, NULL)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS mission_data (
    id              BIGSERIAL PRIMARY KEY,
    db_insert_time  TIMESTAMPTZ NOT NULL DEFAULT now(),
    mission         UUID,
    type            VARCHAR(250),
    temperature     DOUBLE PRECISION,
    humidity        DOUBLE PRECISION,
    location        geography(POINT),
    img             TEXT,
    x               DOUBLE PRECISION,
    y               DOUBLE PRECISION,
    z               DOUBLE PRECISION,
    data            DOUBLE PRECISION,
    jsonData        JSONB,
    device          VARCHAR(250),
    deviceJSON      JSONB
);

CREATE INDEX IF NOT EXISTS mission_data_mission_time_idx
    ON mission_data (mission, db_insert_time DESC);
