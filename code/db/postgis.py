import mission_read
import psycopg2
import json
import os
import queue
import select
import sys
import threading
from functools import wraps
from psycopg2 import extensions
from psycopg2.extras import RealDictCursor

import search_v2


# gunicorn runs one worker with 16 threads (code/start.sh) and this module used
# to hand all of them the same module-level connection. psycopg2 serializes
# concurrent use of a single connection, so every request queued behind every
# other one: one slow mission_data INSERT stalled /maps/ and /readyz for
# seconds at a time, which pulled pods out of the Service and timed out the
# map-maker healthcheck. Threads now borrow a connection from a small pool for
# the length of one call and give it straight back.
#
# Sizing: max_connections on the CNPG cluster is the default 100, shared with dw,
# map-maker and the rest, and the HPA may take this Deployment to 10 replicas.
# The per-pod cost is _POOL_MAX + 1 (the probe connection below), so 10 replicas
# draw 50 of those 100 at full stretch — the previous 8 would have drawn 90 and
# left nothing for anyone else. That ceiling has never actually been reached
# because the cluster has no metrics-server, so the HPA cannot scale past
# minReplicas; sizing for the maximum it is *allowed* to reach is the point.
#
# Four is still well above the concurrency observed in practice (queries are
# single-digit ms now that Redis absorbs the hot path, so one connection serves
# hundreds of calls a second). Exhausting the pool now only makes request threads
# wait — /readyz no longer queues behind them — which is the failure mode to
# prefer: a slow pod rather than one evicted from the Service for being busy.
_POOL_MAX = int(os.environ.get('POSTGRES_POOL_MAX', 4))
# How long a thread waits for a free connection before giving up: longer than any
# healthy query, shorter than the 10s read timeout our callers use.
_POOL_TIMEOUT = float(os.environ.get('POSTGRES_POOL_TIMEOUT', 5))
# Server-side cap on any single pooled statement. A query that scans the whole
# mission_data hypertable (5.5 GB) once held all 4 pool slots for 40-110 s each
# and starved every other endpoint (Ollebo/api#3). With this cap, a regression
# like that fails one request instead of the whole pod. 0 disables it.
_STATEMENT_TIMEOUT_MS = int(os.environ.get('POSTGRES_STATEMENT_TIMEOUT_MS', 30000))
# How far back setPictureUploaded looks for the pending picture row. Bytes
# arrive within minutes of their event (max ~5 min seen over 7 days); the
# window keeps the UPDATE on the newest hypertable chunk instead of all of them.
_PICTURE_MATCH_WINDOW_HOURS = int(os.environ.get('PICTURE_MATCH_WINDOW_HOURS', 24))

_CONNECT_ARGS = dict(
    database=os.environ.get('POSTGRES_DB', 'ollebo'),
    user=os.environ.get('POSTGRES_USER', 'ollebo'),
    host=os.environ.get('POSTGRES_HOST', 'postgis'),
    password=os.environ.get('POSTGRES_PASSWORD', 'olleb0'),
    port=int(os.environ.get('POSTGRES_PORT', 5432)),
    sslmode='disable',
    # Never let a wedged network hold a request thread open indefinitely.
    connect_timeout=int(os.environ.get('POSTGRES_CONNECT_TIMEOUT', 5)),
)
if _STATEMENT_TIMEOUT_MS > 0:
    _CONNECT_ARGS['options'] = '-c statement_timeout={}'.format(_STATEMENT_TIMEOUT_MS)


def _connect():
    c = psycopg2.connect(**_CONNECT_ARGS)
    # Without autocommit psycopg2 opens a transaction for plain SELECTs too and
    # nothing in this module ever ends it, so read-only sessions sat "idle in
    # transaction" indefinitely and held back vacuum. Nothing here spans
    # statements, so committing each one is the same behaviour without that cost.
    c.autocommit = True
    return c


def _usable(c):
    """Whether the idle connection `c` can still be handed out.

    All three checks are local — no round trip on the hot path. The socket one
    matters: when Postgres goes away (a CNPG restart or failover, an admin
    pg_terminate_backend) psycopg2 does not notice until the next statement, so
    `closed` and the transaction status both still say the connection is fine.
    A connection with nothing in flight should have nothing to read; if its
    socket is readable, what is waiting there is the server hanging up.
    """
    if c is None or c.closed:
        return False
    try:
        if c.get_transaction_status() == extensions.TRANSACTION_STATUS_UNKNOWN:
            return False
        return not select.select([c.fileno()], [], [], 0)[0]
    except Exception:
        return False


def _discard(c):
    try:
        c.close()
    except Exception:
        pass


class _Pool:
    """A small blocking connection pool.

    psycopg2.pool.ThreadedConnectionPool raises as soon as every connection is
    checked out, which turns a burst into failed requests; this one makes the
    caller wait instead. Connections open lazily, so an idle pod holds one.
    """

    def __init__(self, maxconn):
        self._idle = queue.LifoQueue()
        self._slots = threading.Semaphore(maxconn)
        self._maxconn = maxconn

    def acquire(self, timeout):
        if not self._slots.acquire(timeout=timeout):
            raise RuntimeError(
                "postgres pool exhausted: {} connections busy for {}s".format(
                    self._maxconn, timeout))
        try:
            while True:
                try:
                    c = self._idle.get_nowait()
                except queue.Empty:
                    return _connect()
                if _usable(c):
                    return c
                # Dropped by the server while it sat idle — open a fresh one.
                _discard(c)
        except Exception:
            self._slots.release()
            raise

    def release(self, c):
        if _usable(c):
            self._idle.put(c)
        else:
            _discard(c)
        self._slots.release()


_pool = _Pool(_POOL_MAX)


class _PooledConnection:
    """The `conn` this module (and start.py's /readyz) already talks to.

    Keeps the psycopg2 connection API — cursor/commit/rollback — but resolves it
    to whichever connection the calling thread currently holds, borrowing one on
    first use. @pooled returns it when the call finishes; start.py releases again
    on request teardown so a handler that touches `conn` directly cannot leak one.
    """

    def __init__(self, pool):
        self._pool = pool
        self._local = threading.local()

    def _current(self):
        c = getattr(self._local, 'conn', None)
        if c is None:
            c = self._pool.acquire(_POOL_TIMEOUT)
            self._local.conn = c
        return c

    def held(self):
        return getattr(self._local, 'conn', None) is not None

    def release(self):
        c = getattr(self._local, 'conn', None)
        if c is None:
            return
        self._local.conn = None
        self._pool.release(c)

    def cursor(self, *args, **kwargs):
        return self._current().cursor(*args, **kwargs)

    def commit(self):
        return self._current().commit()

    def rollback(self):
        return self._current().rollback()

    def __getattr__(self, name):
        return getattr(self._current(), name)


conn = _PooledConnection(_pool)


def releaseConnection():
    """Hand this thread's connection back to the pool; no-op if it holds none."""
    conn.release()


# A connection reserved for /readyz, deliberately outside `_pool`.
#
# The probe used to borrow from the pool like any request, so once all _POOL_MAX
# connections were checked out it blocked for _POOL_TIMEOUT — the same 5s as the
# readinessProbe's timeoutSeconds — and the kubelet pulled a pod that was merely
# busy out of the Service, deepening the pile-up it was already struggling with.
# A readiness probe has to answer "can this pod reach Postgres", never "is this
# pod busy", so it gets a connection request traffic can never hold.
_HEALTH_TIMEOUT = float(os.environ.get('POSTGRES_HEALTH_TIMEOUT', 2))
# Bound the probe server-side as well: a backend wedged on a lock must not hold
# the probe open past the kubelet's own timeout. Both halves of the round trip
# (connect, then execute) stay under _HEALTH_TIMEOUT.
_HEALTH_CONNECT_ARGS = dict(
    _CONNECT_ARGS,
    connect_timeout=max(1, int(_HEALTH_TIMEOUT)),
    options='-c statement_timeout={}'.format(int(_HEALTH_TIMEOUT * 1000)),
)
_health_lock = threading.Lock()
_health_conn = None


def healthcheck():
    """SELECT 1 for /readyz. Returns None if reachable, raises if not."""
    global _health_conn
    if not _health_lock.acquire(timeout=_HEALTH_TIMEOUT):
        # Nothing but another probe can hold this lock, so a probe is still in
        # flight: it is stuck on the server, not queued behind request traffic.
        raise RuntimeError(
            'postgres healthcheck still in flight after {}s'.format(
                _HEALTH_TIMEOUT))
    try:
        # Two attempts: the probe connection sits idle between runs, so a CNPG
        # restart or failover can drop it without psycopg2 noticing until this
        # statement. Reconnecting once turns that into a slower ok rather than a
        # spurious 503 that would evict a pod whose database is in fact fine.
        for attempt in (1, 2):
            c = _health_conn
            if not _usable(c):
                if c is not None:
                    _discard(c)
                _health_conn = c = psycopg2.connect(**_HEALTH_CONNECT_ARGS)
                c.autocommit = True
            try:
                with c.cursor() as cur:
                    cur.execute('SELECT 1')
                    cur.fetchone()
                return
            except Exception:
                _discard(c)
                _health_conn = None
                if attempt == 2:
                    raise
    finally:
        _health_lock.release()


def pooled(fn):
    """Give `fn` a connection for its duration and return it when it exits.

    A nested call reuses the caller's connection: only the frame that actually
    borrowed it releases. Cursors never outlive the call — every function here
    materializes its rows before returning — so the connection is free for
    another thread immediately.
    """

    @wraps(fn)
    def wrapper(*args, **kwargs):
        borrowed = not conn.held()
        try:
            return fn(*args, **kwargs)
        finally:
            if borrowed:
                conn.release()

    return wrapper


# Fail fast at boot the way the old module-level connect() did: a process that
# cannot reach Postgres should not come up and start answering probes.
print("Connecting to database")
try:
    _boot_conn = _pool.acquire(_POOL_TIMEOUT)
    _pool.release(_boot_conn)
except Exception as e:
    print("ERROR: Could not connect to Postgres instance: {}".format(e))
    sys.exit()

# Execute a command: create datacamp_courses table
#cur.execute("""CREATE TABLE datacamp_courses(
#            course_id SERIAL PRIMARY KEY,
#            course_name VARCHAR (50) UNIQUE NOT NULL,
#            course_instructor VARCHAR (100) NOT NULL,
#            topic VARCHAR (20) NOT NULL);
#            """)
## Make the changes to the database persistent
#conn.commit()
# Close cursor and communication with the database


#cur = conn.cursor()
#cur.execute("""CREATE TABLE maps(
#        id SERIAL PRIMARY KEY,
#        name VARCHAR (250),
#        tags VARCHAR (250),
#        status VARCHAR (250),
#        access VARCHAR (250),
#        originFile VARCHAR (250),
#        mapid VARCHAR (250),
#        accessid VARCHAR (250),
#        action VARCHAR (250),
#        location geography(POINT));
#""")
#conn.commit()


@pooled
def addDataDb(json, db="maps"):
    query = (
        "INSERT INTO maps (creator_id, space_id, asset_id, name, tags, status, "
        "access, originFile, mapid, accessid, action, location) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);"
    )
    data = (
        json['creator_id'],
        json['space_id'],
        json['asset_id'],
        json['name'],
        json['tags'],
        json['status'],
        json['access'],
        json['originFile'],
        json['mapid'],
        json['accessid'],
        json['action'],
        "Point({} {})".format(json['location'][0], json['location'][1]),
    )

    cur = conn.cursor()
    try:
        cur.execute(query, data)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("ERROR addDataDb failed: mapid={} err={}".format(json.get('mapid'), e))
        raise
    return {"data": "accepted", "mapid": json.get('mapid')}


# Worker reports progress via `action`; the maps_status_check constraint only
# permits four status values, so map every RENDER callback to one of them.
_ACTION_TO_STATUS = {
    "makingMap": "processing",
    "ready": "ready",
    "partial": "ready",
    "error": "failed",
}

# Publish-only callbacks (spridningstillstand.md): they never touch the private
# render (status/tilesurl/mapdata), only the publish state.
PUBLISH_ACTIONS = ("publicReady", "publicRefused", "unpublished", "unpublishFailed")

# Permit-package callbacks (exportPermitPackage): they only touch map_permit,
# never the map's render or publish state.
EXPORT_ACTIONS = ("exportReady", "exportFailed")

_PUBLISH_STATUSES = ("private", "rendering", "pending_review", "public", "rejected")


def _audit(cur, action, mapid, space_id, actor="map-maker", bbox=None, resolution=None,
           max_zoom=None, material=None, legal_basis=None, detail=None):
    # publication_audit is append-only (policy 5.7); schema lives in dw (028).
    cur.execute(
        "INSERT INTO publication_audit (action, dataset_id, space_id, actor, bbox, "
        "resolution_m, max_zoom, material_type, legal_basis, detail) "
        "VALUES (%s, %s::uuid, %s::uuid, %s, %s, %s, %s, %s, %s, %s)",
        [action, mapid, space_id, actor,
         json.dumps(bbox) if bbox is not None else None,
         resolution, max_zoom, material, legal_basis,
         json.dumps(detail) if detail is not None else None],
    )


def _open_review(cur, mapid, space_id, reason, detail):
    # One open case per map + reason (policy section 10).
    cur.execute(
        "INSERT INTO compliance_review (id, space_id, object_type, object_id, reason, detail) "
        "SELECT gen_random_uuid(), %s::uuid, 'map', %s::uuid, %s, %s "
        "WHERE NOT EXISTS (SELECT 1 FROM compliance_review WHERE object_id = %s::uuid "
        "AND reason = %s AND status = 'open')",
        [space_id, mapid, reason[:80], json.dumps(detail), mapid, reason[:80]],
    )


def _apply_publish_outcome(cur, jsonData, render_failed=False):
    """Store the worker's public-render outcome (spridningstillstand.md).

    Only applied while the row is still 'rendering': if a member unpublished or
    a reviewer rejected meanwhile, the late result is ignored (map-maker removes
    that public set when it processes the unpublish queued after it).
    Returns the new publish_status, or None when nothing changed."""
    mapid = jsonData["mapid"]
    status = jsonData.get("publishStatus")
    if render_failed:
        status, jsonData = "private", {**jsonData, "publishReason": "render_failed"}
    if status not in _PUBLISH_STATUSES or status == "rendering":
        return None
    public_url = jsonData.get("publicTilesURL")
    if status == "public" and not public_url:
        status = "pending_review"
        jsonData = {**jsonData, "publishReason": "public_url_missing"}
    is_public = status == "public"
    reason = jsonData.get("publishReason") or None
    cur.execute(
        "UPDATE maps SET publish_status = %s, publish_reason = %s, "
        "public_tilesurl = %s, public_maxzoom = %s, public_resolution_m = %s, "
        "material_type = COALESCE(%s, material_type), updated_at = now() "
        "WHERE mapid = %s::uuid AND publish_status = 'rendering' "
        "RETURNING space_id::text, material_type",
        [status, (reason or "")[:300] or None,
         public_url if is_public else None,
         jsonData.get("publicMaxZoom") if is_public else None,
         jsonData.get("publicResolutionM") if is_public else None,
         jsonData.get("materialType"), mapid],
    )
    row = cur.fetchone()
    if row is None:
        print("publish outcome ignored for {} (no longer rendering)".format(mapid))
        return None
    space_id, material = row[0], row[1]
    detail = {
        "complianceDetail": jsonData.get("complianceDetail"),
        "inputType": jsonData.get("inputType"),
        "reason": reason,
    }
    if is_public:
        _audit(cur, "publish", mapid, space_id,
               bbox=jsonData.get("publicBbox"),
               resolution=jsonData.get("publicResolutionM"),
               max_zoom=jsonData.get("publicMaxZoom"),
               material=material,
               legal_basis=jsonData.get("legalBasis"),
               detail={**detail, "crs": jsonData.get("publicCrs"),
                       "maxZoomRetina": jsonData.get("publicMaxZoomRetina"),
                       "tilesUrl": public_url})
    elif status == "pending_review":
        _open_review(cur, mapid, space_id, (reason or "unknown").split(":")[0], detail)
    elif status == "rejected":
        _audit(cur, "publish_refused", mapid, space_id, material=material, detail=detail)
    return status


def _update_export(cur, jsonData):
    """Record a permit material package (map_permit, schema in dw 029).
    Returns True if the map exists."""
    mapid, action = jsonData["mapid"], jsonData["action"]
    export = jsonData.get("permitExport") or {}
    ready = action == "exportReady"
    files = [
        {"name": str(f.get("name"))[:200], "key": str(f.get("key"))[:500], "bytes": int(f.get("bytes") or 0)}
        for f in (export.get("files") or []) if f.get("name") and f.get("key")
    ] if ready else []
    cur.execute(
        "INSERT INTO map_permit (mapid, space_id, export_status, export_files, export_error, export_at) "
        "SELECT mapid, space_id, %s, %s, %s, now() FROM maps WHERE mapid = %s::uuid "
        "ON CONFLICT (mapid) DO UPDATE SET export_status = EXCLUDED.export_status, "
        "export_files = EXCLUDED.export_files, export_error = EXCLUDED.export_error, "
        "export_at = EXCLUDED.export_at, updated_at = now() "
        "RETURNING space_id::text",
        ["ready" if ready else "failed", json.dumps(files),
         None if ready else str(export.get("error") or "export failed")[:300], mapid],
    )
    row = cur.fetchone()
    if row and ready:
        # The package is full resolution and stays inside the space; logged
        # as an export event (policy 5.7), not a publication.
        _audit(cur, "permit_export", mapid, row[0],
               detail={"files": len(files), "tiles": export.get("tiles"),
                       "totalBytes": export.get("totalBytes"), "areaKm2": export.get("areaKm2")})
    return row is not None


def _update_publish_only(cur, jsonData):
    mapid, action = jsonData["mapid"], jsonData["action"]
    if action == "unpublished":
        cur.execute(
            "UPDATE maps SET action = %s, public_tilesurl = NULL, public_maxzoom = NULL, "
            "public_resolution_m = NULL, updated_at = now(), "
            "publish_status = CASE WHEN publish_status IN ('public', 'rendering') "
            "THEN 'private' ELSE publish_status END "
            "WHERE mapid = %s::uuid",
            [action, mapid],
        )
    elif action == "unpublishFailed":
        # The public set may still exist: hide it and put it in front of a human.
        cur.execute(
            "UPDATE maps SET action = %s, public_tilesurl = NULL, "
            "publish_status = 'pending_review', publish_reason = %s, updated_at = now() "
            "WHERE mapid = %s::uuid RETURNING space_id::text",
            [action, (jsonData.get("publishReason") or "unpublish_failed")[:300], mapid],
        )
        row = cur.fetchone()
        if row:
            _open_review(cur, mapid, row[0], "unpublish_failed",
                         {"detail": jsonData.get("publishReason")})
    else:  # publicReady / publicRefused
        cur.execute("UPDATE maps SET action = %s, updated_at = now() WHERE mapid = %s::uuid",
                    [action, mapid])
        _apply_publish_outcome(cur, jsonData)
    return cur.rowcount


@pooled
def updateMapDataDb(jsonData, db="maps"):
    mapid = jsonData['mapid']
    action = jsonData['action']

    if action in EXPORT_ACTIONS:
        cur = conn.cursor()
        try:
            found = _update_export(cur, jsonData)
        except Exception as e:
            conn.rollback()
            print("ERROR updateMapDataDb export failed: mapid={} action={} err={}".format(mapid, action, e))
            raise
        conn.commit()
        if not found:
            return {"error": "unknown mapid", "mapid": mapid}
        return {"data": "saved", "mapid": mapid}

    if action in PUBLISH_ACTIONS:
        cur = conn.cursor()
        try:
            _update_publish_only(cur, jsonData)
            cur.execute("SELECT 1 FROM maps WHERE mapid = %s::uuid", [mapid])
            found = cur.fetchone() is not None
        except Exception as e:
            conn.rollback()
            print("ERROR updateMapDataDb publish failed: mapid={} action={} err={}".format(mapid, action, e))
            raise
        conn.commit()
        if not found:
            return {"error": "unknown mapid", "mapid": mapid}
        return {"data": "saved", "mapid": mapid}

    status = _ACTION_TO_STATUS.get(action)
    if status is None:
        print("ERROR updateMapDataDb unknown action: mapid={} action={}".format(mapid, action))
        return {"error": "unknown action", "action": action}

    sets = ["status = %s", "action = %s", "updated_at = now()"]
    params = [status, action]

    mapData = jsonData.get('mapData') or {}
    if mapData:
        sets.append("mapdata = %s")
        params.append(json.dumps({
            **mapData,
            'inputType': jsonData.get('inputType'),
            'variants': jsonData.get('variants'),
            'publicVariants': jsonData.get('publicVariants') or [],
        }))
        loc = mapData.get('location')
        if loc:
            sets.append("location = ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)::geography")
            params.append(json.dumps(loc))
        area = mapData.get('area')
        if area:
            sets.append("area = ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)::geography")
            params.append(json.dumps(area))

    tiles_url = jsonData.get('tilesURL')
    if tiles_url and tiles_url != "none":
        sets.append("tilesurl = %s")
        params.append(tiles_url)

    params.append(mapid)
    query = "UPDATE maps SET " + ", ".join(sets) + " WHERE mapid = %s::uuid;"

    cur = conn.cursor()
    try:
        cur.execute(query, params)
        rowcount = cur.rowcount
        if rowcount and action != "makingMap":
            _apply_publish_outcome(cur, jsonData, render_failed=(status == "failed"))
        if rowcount and mapData:
            _apply_search_columns(cur, mapid, mapData)
    except Exception as e:
        conn.rollback()
        print("ERROR updateMapDataDb failed: mapid={} action={} status={} err={}".format(mapid, action, status, e))
        raise
    conn.commit()
    if rowcount == 0:
        print("ERROR updateMapDataDb no row matched: mapid={} action={}".format(mapid, action))
        return {"error": "unknown mapid", "mapid": mapid}
    return {"data": "saved", "mapid": mapid}


def _apply_search_columns(cur, mapid, mapData):
    """Fill maps.footprint / captured_at for search v2 (dw migration 033).

    Best effort: connections here are autocommit (see the pool), so the main
    update is already durable. If the columns do not exist yet (api rolled out
    before the migration) or the geometry is bad, log and carry on.
    """
    footprint = search_v2.footprint_geojson(mapData)
    day = search_v2.capture_date(mapData)
    try:
        if footprint:
            cur.execute(
                "UPDATE maps SET footprint = ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)::geography "
                "WHERE mapid = %s::uuid",
                (json.dumps(footprint), mapid),
            )
        # Never overwrite a capture time dw already set from the drone site.
        if day:
            cur.execute(
                "UPDATE maps SET captured_at = ((%s::date)::timestamp + interval '12 hours') AT TIME ZONE 'UTC', "
                "captured_source = 'capture_date' WHERE mapid = %s::uuid AND captured_at IS NULL",
                (day, mapid),
            )
        cur.execute(
            "UPDATE maps SET captured_at = created_at AT TIME ZONE 'UTC', captured_source = 'created_at' "
            "WHERE mapid = %s::uuid AND captured_at IS NULL",
            (mapid,),
        )
    except Exception as e:
        print("WARN search columns not updated: mapid={} err={}".format(mapid, e))
        try:
            conn.rollback()  # no-op under autocommit; keeps a non-autocommit conn usable
        except Exception:
            pass


def _visibility_clause(groups):
    # MAPS. `groups` are the caller's authorized space_ids — validated canonical
    # UUIDs from jwt_auth.get_auth_context, so the `::uuid[]` cast below is safe.
    # A map is visible outside its space only once its coarse public render
    # passed (publish_status = 'public'); `access` alone is just a request.
    if not groups:
        return ("publish_status = %s", ['public'])
    return ("(publish_status = %s OR space_id = ANY(%s::uuid[]))", ['public', list(groups)])


def _model_visibility_clause(groups):
    # 3D models are never public (spridningstillstand.md section 3).
    if not groups:
        return ("FALSE", [])
    return ("space_id = ANY(%s::uuid[])", [list(groups)])


# Columns that describe the PRIVATE, full-resolution map. Stripped from every
# row the caller is not a member of (spridningstillstand.md 5.6).
_PRIVATE_MAP_FIELDS = ("mapdata", "originfile", "asset_id", "creator_id", "accessid",
                       "mapserver_id", "mapserver_map_key", "publish_reason")


def public_map_view(rows, groups=None):
    """Rewrite map rows for the caller: members see everything; for anyone else
    `tilesurl` becomes the coarse public URL and private fields are dropped."""
    member = set(str(g).lower() for g in (groups or ()))
    if not isinstance(rows, list):
        return rows
    out = []
    for row in rows:
        if str(row.get("space_id", "")).lower() in member:
            out.append(row)
            continue
        if row.get("publish_status") != "public" or not row.get("public_tilesurl"):
            continue
        clean = {k: v for k, v in row.items() if k not in _PRIVATE_MAP_FIELDS}
        clean["tilesurl"] = row["public_tilesurl"]
        out.append(clean)
    return out


@pooled
def getDataDb(db="maps", groups=None):
    print("Getting data from db all")
    vis_sql, vis_params = _visibility_clause(groups)
    query = (
        "SELECT *, ST_AsGeoJSON(location), "
        "TO_CHAR(created_at, 'YYYY-MM-DD') AS created_at, "
        "TO_CHAR(updated_at, 'YYYY-MM-DD') AS updated_at "
        "FROM maps WHERE " + vis_sql
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, vis_params)
        return public_map_view(cur.fetchall(), groups)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print("getDataDb failed: {}".format(e))
        return {"error": str(e)}

####
## Missions
####
@pooled
def getMissions(spaceID, status):
    print("Getting close data from db")
    postgreSQL_select_Query = "select * from missions "
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(postgreSQL_select_Query)
    maps = json.dumps(cur.fetchall(), indent=4, sort_keys=True, default=str)
    return maps


@pooled
def getMission(id):
    print("Getting close data from db")
    postgreSQL_select_Query = "select * from missions  where id = '"+str(id)+"'"
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(postgreSQL_select_Query)
    mission = json.dumps(cur.fetchall(), indent=4, sort_keys=True, default=str)
    return mission


# Columns a reader may see. Deliberately excludes `key` (the ingest secret),
# video publish credentials/ingest URL and the device upload/stream URLs.
_MISSION_PUBLIC_COLS = (
    "id, name, space_id, is_public, tags, "
    "number_of_events, number_of_pictures, "
    "to_char(created_at, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS created_at, "
    "to_char(updated_at, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS updated_at, "
    "to_char(stats_updated_at, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS stats_updated_at"
)


@pooled
def listMissionsScoped(groups, limit=200, offset=0):
    vis_sql, vis_params = mission_read.visibility_clause(groups)
    query = ("SELECT " + _MISSION_PUBLIC_COLS + " FROM missions WHERE " + vis_sql +
             " ORDER BY created_at DESC, id LIMIT %s OFFSET %s")
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, vis_params + [int(limit) + 1, int(offset)])
        return mission_read.strip_foreign_space(cur.fetchall(), groups)
    except Exception as e:
        conn.rollback()
        print("listMissionsScoped failed: {}".format(e))
        return None


@pooled
def getMissionScoped(mission_id, groups):
    vis_sql, vis_params = mission_read.visibility_clause(groups)
    query = ("SELECT " + _MISSION_PUBLIC_COLS + " FROM missions WHERE id = %s::uuid AND " + vis_sql)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, [str(mission_id)] + vis_params)
        rows = mission_read.strip_foreign_space(cur.fetchall(), groups)
        return rows[0] if rows else None
    except Exception as e:
        conn.rollback()
        print("getMissionScoped failed: {}".format(e))
        return None


_EVENT_COLS = (
    "mission, type, temperature, humidity, "
    "ST_AsGeoJSON(location) AS location, "
    "img, x, y, z, data, jsonData, device, deviceJSON, "
    "to_char(db_insert_time AT TIME ZONE 'UTC', "
    "'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') AS db_insert_time"
)


def _parse_event_locations(rows):
    for row in rows:
        if row.get("location"):
            try:
                row["location"] = json.loads(row["location"])
            except (TypeError, ValueError):
                pass
    return rows


@pooled
def getEventsRange(mission_id, start, end, etype=None, limit=200, offset=0):
    """Mission history between two tz-aware instants, oldest first.

    `"time"` is the hypertable partition column (naive, server-local). It is
    bounded by the range plus a day either side for devices with skewed clocks,
    so only the relevant chunks are read (see getRecentEvents / Ollebo/api#3).
    """
    query = (
        "SELECT " + _EVENT_COLS + " FROM mission_data "
        "WHERE mission = %s "
        "AND \"time\" >= (%s::timestamptz AT TIME ZONE current_setting('TimeZone')) - interval '1 day' "
        "AND \"time\" <= (%s::timestamptz AT TIME ZONE current_setting('TimeZone')) + interval '1 day' "
        "AND db_insert_time >= %s AND db_insert_time < %s "
    )
    params = [str(mission_id), start, end, start, end]
    if etype:
        query += "AND type = %s "
        params.append(etype)
    query += "ORDER BY db_insert_time ASC LIMIT %s OFFSET %s"
    params += [int(limit) + 1, int(offset)]
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, params)
        return _parse_event_locations(cur.fetchall())
    except Exception as e:
        conn.rollback()
        print("getEventsRange failed: {}".format(e))
        return None


@pooled
def listPictureEvents(mission_id, limit=200, offset=0):
    """Picture events for a mission, newest first. Never exposes `img` (the raw
    object URL); clients fetch bytes through the member-only picture route."""
    query = (
        "SELECT jsonData->>'picture_id' AS picture_id, "
        "jsonData->>'status' AS status, "
        "ST_AsGeoJSON(location) AS location, z, device, "
        "to_char(db_insert_time AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') AS db_insert_time "
        "FROM mission_data WHERE mission = %s AND type = 'picture' "
        "AND jsonData->>'picture_id' IS NOT NULL "
        "AND \"time\" >= LOCALTIMESTAMP - interval '31 days' "
        "ORDER BY db_insert_time DESC LIMIT %s OFFSET %s"
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, (str(mission_id), int(limit) + 1, int(offset)))
        return _parse_event_locations(cur.fetchall())
    except Exception as e:
        conn.rollback()
        print("listPictureEvents failed: {}".format(e))
        return None


@pooled
def getMapScoped(mapid, groups=None):
    """One map by id, with the same visibility and public rewrite as the list."""
    vis_sql, vis_params = _visibility_clause(groups)
    query = (
        "SELECT *, ST_AsGeoJSON(location), "
        "TO_CHAR(created_at, 'YYYY-MM-DD') AS created_at, "
        "TO_CHAR(updated_at, 'YYYY-MM-DD') AS updated_at "
        "FROM maps WHERE mapid = %s::uuid AND " + vis_sql
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, [str(mapid)] + vis_params)
        rows = public_map_view(cur.fetchall(), groups)
        return rows[0] if rows else None
    except Exception as e:
        conn.rollback()
        print("getMapScoped failed: {}".format(e))
        return None


@pooled
def missionExists(mission_id):
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM missions WHERE id = %s LIMIT 1", (str(mission_id),))
        return cur.fetchone() is not None
    except Exception as e:
        print("missionExists failed: {}".format(e))
        try:
            conn.rollback()
        except Exception:
            pass
        return False


@pooled
def missionExistsByKey(key):
    # Mission clients authenticate with the mission key; accept the id too so callers
    # passing an id still validate.
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM missions WHERE key = %s OR id = %s LIMIT 1",
                    (str(key), str(key)))
        return cur.fetchone() is not None
    except Exception as e:
        print("missionExistsByKey failed: {}".format(e))
        try:
            conn.rollback()
        except Exception:
            pass
        return False


@pooled
def getMissionByKey(key):
    # Resolves a mission from either its key or its id. `is_public` drives read
    # visibility (public missions stream without auth; non-public ones require a
    # JWT whose groups contain space_id). Feeds both ingest and read authorization.
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, name, space_id, is_public FROM missions "
            "WHERE key = %s OR id = %s LIMIT 1",
            (str(key), str(key)))
        return cur.fetchone()
    except Exception as e:
        print("getMissionByKey failed: {}".format(e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None


@pooled
def getMissionHello(key):
    # Full mission profile for the boot-time "hello" handshake (media URLs + stats).
    # Accepts key or id like getMissionByKey. Kept separate from getMissionByKey so
    # the cached auth hot path (event.resolve_mission) keeps its minimal column set.
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, name, space_id, is_public, "
            "camera_stream_low_url, camera_stream_medium_url, camera_stream_high_url, "
            "picture_upload_low_url, picture_upload_medium_url, picture_upload_high_url, "
            "number_of_events, number_of_pictures, stats_updated_at "
            "FROM missions WHERE key = %s OR id = %s LIMIT 1",
            (str(key), str(key)))
        return cur.fetchone()
    except Exception as e:
        print("getMissionHello failed: {}".format(e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None


@pooled
def getSpaceKey(space_id):
    try:
        cur = conn.cursor()
        cur.execute("SELECT key FROM space WHERE id = %s LIMIT 1", (str(space_id),))
        row = cur.fetchone()
    except Exception as e:
        print("getSpaceKey failed: space_id={} err={}".format(space_id, e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    if row is None:
        return None
    return row[0]


@pooled
def getSpaceIdByKey(key):
    """space.id (text) for a per-space API key, or None. Used for read-only
    API-token auth on search."""
    if not isinstance(key, str) or not key or len(key) > 255:
        return None
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT id::text FROM space WHERE key = %s AND COALESCE(is_deleted, FALSE) = FALSE LIMIT 1",
            (key,),
        )
        row = cur.fetchone()
    except Exception as e:
        print("getSpaceIdByKey failed: err={}".format(e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    return row[0] if row else None


@pooled
def getMapSpaceId(mapid):
    try:
        cur = conn.cursor()
        cur.execute("SELECT space_id::text FROM maps WHERE mapid = %s LIMIT 1", (str(mapid),))
        row = cur.fetchone()
    except Exception as e:
        print("getMapSpaceId failed: mapid={} err={}".format(mapid, e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    if row is None:
        return None
    return row[0]


####
## Models (mirror of maps: worker copies the file, then PATCH /models/<id>)
####
from model_fields import ACTION_TO_STATUS as _MODEL_ACTION_TO_STATUS, parse_model_update


@pooled
def getModelSpaceId(modelid):
    try:
        cur = conn.cursor()
        cur.execute("SELECT space_id::text FROM model WHERE modelid = %s LIMIT 1", (str(modelid),))
        row = cur.fetchone()
    except Exception as e:
        print("getModelSpaceId failed: modelid={} err={}".format(modelid, e))
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    if row is None:
        return None
    return row[0]


@pooled
def updateModelDataDb(jsonData, db="model"):
    modelid = jsonData['modelid']
    action = jsonData['action']
    status = _MODEL_ACTION_TO_STATUS.get(action)
    if status is None:
        print("ERROR updateModelDataDb unknown action: modelid={} action={}".format(modelid, action))
        return {"error": "unknown action", "action": action}

    sets = ["status = %s", "updated_at = now()"]
    params = [status]

    # The worker copies the file to the public/private bucket and reports the
    # new object key; store it as the served originfile.
    origin = jsonData.get('originFile') or jsonData.get('originfile')
    if origin:
        sets.append("originfile = %s")
        params.append(origin)

    # 3D fields (dw migration 035): format, kind, entry file, version,
    # placement, footprint, error. Only the ones the worker sent are written.
    columns, footprint, bad = parse_model_update(jsonData)
    if bad:
        print("ERROR updateModelDataDb bad fields: modelid={} fields={}".format(modelid, bad))
        return {"error": "invalid payload", "missing": bad}
    # A model that is ready has no error left over from an earlier try.
    if status == "ready":
        columns.setdefault("error", None)
    for column, value in columns.items():
        sets.append(column + " = %s")
        params.append(value)
    if footprint is not None:
        sets.append("footprint = ST_GeomFromGeoJSON(%s)::geography")
        params.append(footprint)

    params.append(modelid)
    query = ("UPDATE model SET " + ", ".join(sets)
             + " WHERE modelid = %s::uuid RETURNING space_id::text;")

    cur = conn.cursor()
    try:
        cur.execute(query, params)
        row = cur.fetchone()
    except Exception as e:
        conn.rollback()
        print("ERROR updateModelDataDb failed: modelid={} action={} err={}".format(modelid, action, e))
        raise
    conn.commit()
    if row is None:
        print("ERROR updateModelDataDb no row matched: modelid={} action={}".format(modelid, action))
        return {"error": "unknown modelid", "modelid": modelid}

    return {"data": "saved", "modelid": modelid, "status": status, "space_id": row[0]}


@pooled
def getModelsDb(groups=None):
    vis_sql, vis_params = _model_visibility_clause(groups)
    query = (
        "SELECT *, "
        "TO_CHAR(created_at, 'YYYY-MM-DD') AS created_at, "
        "TO_CHAR(updated_at, 'YYYY-MM-DD') AS updated_at, "
        # geography comes back as hex WKB; send GeoJSON instead.
        "ST_AsGeoJSON(footprint)::json AS footprint "
        "FROM model WHERE " + vis_sql
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, vis_params)
        return cur.fetchall()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print("getModelsDb failed: {}".format(e))
        return {"error": str(e)}


####
## Events / mission_data
####
@pooled
def addEvent(jsonData, db="mission_data", mission_id="none"):
    type = jsonData.get('type', 'none')
    db_insert_time = "now()"

    temp = jsonData.get('temp', 0)
    humidity = jsonData.get('humidity', 0)
    geopoint = jsonData.get('geopoint', [0, 0])
    img = jsonData.get('img', "none")
    x = jsonData.get('x', 0)
    y = jsonData.get('y', 0)
    z = jsonData.get('z', 0)
    data_val = jsonData.get('data', 0)
    try:
        jsonDataSql = json.dumps(jsonData['jsonData'])
    except KeyError:
        jsonDataSql = json.dumps({"value": "none"})
    device = jsonData.get('device', "none")
    try:
        deviceJSON = json.dumps(jsonData['deviceJson'])
    except KeyError:
        deviceJSON = json.dumps({"value": "none"})

    query = (
        "INSERT INTO mission_data "
        "(db_insert_time, mission, type, temperature, humidity, location, "
        "img, x, y, z, data, jsonData, device, deviceJSON) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);"
    )
    values = (
        db_insert_time,
        mission_id,
        type,
        temp,
        humidity,
        "Point({} {})".format(geopoint[0], geopoint[1]),
        img,
        x,
        y,
        z,
        data_val,
        jsonDataSql,
        device,
        deviceJSON,
    )

    cur = conn.cursor()
    try:
        cur.execute(query, values)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("addEvent failed: {}".format(e))
        return {"error": str(e)}
    return {"data": "stored"}


@pooled
def getRecentEvents(mission_id, minutes=15):
    minutes = max(1, min(int(minutes), 60))
    query = (
        "SELECT mission, type, temperature, humidity, "
        "ST_AsGeoJSON(location) AS location, "
        "img, x, y, z, data, jsonData, device, deviceJSON, "
        "to_char(db_insert_time AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') AS db_insert_time "
        "FROM mission_data "
        "WHERE mission = %s "
        # Bound on the hypertable's partition column so only the newest chunk
        # is read; db_insert_time has no index and alone forced a full scan
        # (Ollebo/api#3). The extra day covers devices with skewed clocks.
        "AND \"time\" >= LOCALTIMESTAMP - (%s || ' minutes')::interval - interval '1 day' "
        "AND db_insert_time >= NOW() - (%s || ' minutes')::interval "
        "ORDER BY db_insert_time ASC"
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, (mission_id, str(minutes), str(minutes)))
        rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print("getRecentEvents failed: {}".format(e))
        return []

    for row in rows:
        if row.get("location"):
            try:
                row["location"] = json.loads(row["location"])
            except (TypeError, ValueError):
                pass
    return rows


@pooled
def setPictureUploaded(mission_id, picture_id, url):
    """Phase 2 of the two-phase picture flow: the bytes finally arrived.

    Flip the pending `type=picture` row (matched by its jsonData picture_id) to
    `uploaded`, recording the stored object URL in `img`. If no pending row
    exists yet (bytes can arrive before the event on a flaky link), insert a
    fresh picture row already marked uploaded so nothing is lost.

    Returns {"data": "uploaded"|"created"} or {"error": ...}.
    """
    update = (
        "UPDATE mission_data "
        "SET img = %s, "
        "    jsonData = COALESCE(jsonData, '{}'::jsonb) "
        "        || jsonb_build_object('status', 'uploaded', 'uploaded_at', "
        "           to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"')) "
        "WHERE mission = %s AND type = 'picture' "
        "AND jsonData->>'picture_id' = %s "
        # Only recent chunks: without this the UPDATE scanned all 12.5M rows of
        # the mission (40-110 s) and held a pool slot the whole time (Ollebo/api#3).
        "AND \"time\" >= LOCALTIMESTAMP - make_interval(hours => %s)"
    )
    cur = conn.cursor()
    try:
        cur.execute(update, (url, mission_id, picture_id, _PICTURE_MATCH_WINDOW_HOURS))
        if cur.rowcount == 0:
            insert = (
                "INSERT INTO mission_data "
                "(db_insert_time, mission, type, temperature, humidity, location, "
                "img, x, y, z, data, jsonData, device, deviceJSON) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);"
            )
            jsonDataSql = json.dumps({"picture_id": picture_id, "status": "uploaded"})
            deviceJSON = json.dumps({"value": "none"})
            cur.execute(insert, (
                "now()", mission_id, "picture", 0, 0,
                "Point(0 0)", url, 0, 0, 0, 0, jsonDataSql, "none", deviceJSON,
            ))
            conn.commit()
            return {"data": "created"}
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("setPictureUploaded failed: {}".format(e))
        return {"error": str(e)}
    return {"data": "uploaded"}


####
## Search (replaces Meilisearch)
####
@pooled
def searchMaps(payload, groups=None):
    print("Searching maps in postgis")
    name = payload.get("name")
    tags = payload.get("tags")
    fromdate = payload.get("fromdate")
    todate = payload.get("todate")

    vis_sql, vis_params = _visibility_clause(groups)
    # Only surface finished maps; visibility still applies (public + entitled private).
    clauses = [vis_sql, "status = %s"]
    params = list(vis_params) + ["ready"]

    if name:
        clauses.append("name ILIKE %s")
        params.append("%{}%".format(name))
    if tags:
        clauses.append("tags ILIKE %s")
        params.append("%{}%".format(tags))
    if fromdate:
        clauses.append("created_at >= %s")
        params.append(fromdate)
    if todate:
        clauses.append("created_at <= %s")
        params.append(todate)

    where = " WHERE " + " AND ".join(clauses)
    query = (
        "SELECT *, ST_AsGeoJSON(location) AS geometry, "
        "TO_CHAR(created_at, 'YYYY-MM-DD') AS created_at, "
        "TO_CHAR(updated_at, 'YYYY-MM-DD') AS updated_at "
        "FROM maps" + where
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(query, params)
        return public_map_view(cur.fetchall(), groups)
    except Exception as e:
        conn.rollback()
        print("searchMaps failed: {}".format(e))
        return {"error": str(e)}

####
## Search v2: scope, area, date-times, time series
####
_V2_COLUMNS = (
    "mapid::text AS mapid, name, tags, status, material_type, quality_score, "
    "space_id::text AS space_id, publish_status, tilesurl, public_tilesurl, "
    "to_char(captured_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS captured_at, "
    "to_char(captured_end_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS captured_end_at, "
    "to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS created_at, "
    "ST_AsGeoJSON(location) AS geometry, "
    "ST_AsGeoJSON(footprint::geometry) AS footprint"
)


def _v2_items(rows, groups):
    """Visibility + shape. public_map_view swaps in the coarse public tiles for
    non-members; this never exposes private fields (none are selected)."""
    member = set(str(g).lower() for g in (groups or ()))
    items = []
    for row in public_map_view(rows, groups):
        mine = str(row.get("space_id", "")).lower() in member
        row["scope"] = "mine" if mine else "public"
        row.pop("public_tilesurl", None)
        if not mine:
            row.pop("space_id", None)
        for k in ("geometry", "footprint"):
            if isinstance(row.get(k), str):
                row[k] = json.loads(row[k])
        items.append(row)
    return items


@pooled
def searchMapsV2(q, groups=None):
    vis_sql, vis_params = _visibility_clause(groups)
    built = search_v2.build_search(q, groups, vis_sql, vis_params)
    if built is None:
        return {"items": [], "total": 0, "next": None}
    where, params, order_sql, order_params = built
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute("SELECT COUNT(*) AS n FROM maps" + where, params)
        total = cur.fetchone()["n"]
        cur.execute(
            "SELECT " + _V2_COLUMNS + " FROM maps" + where
            + " ORDER BY " + order_sql + " LIMIT %s OFFSET %s",
            params + order_params + [q["limit"], q["offset"]],
        )
        items = _v2_items(cur.fetchall(), groups)
    except Exception as e:
        conn.rollback()
        print("searchMapsV2 failed: {}".format(e))
        raise
    nxt = q["offset"] + q["limit"]
    return {"items": items, "total": total, "next": nxt if nxt < total else None}


@pooled
def searchSeriesV2(q, groups=None):
    """Maps covering (about) the same area, oldest first, plus per-day counts."""
    vis_sql, vis_params = _visibility_clause(groups)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if q["mapid"]:
            # The anchor must itself be visible to the caller.
            cur.execute(
                "SELECT footprint::geometry AS g, material_type FROM maps WHERE mapid = %s::uuid AND "
                + vis_sql + " AND footprint IS NOT NULL",
                [q["mapid"]] + list(vis_params),
            )
            anchor = cur.fetchone()
            if anchor is None:
                return {"items": [], "buckets": [], "total": 0, "anchor": None}
            anchor_sql = "SELECT %s::geometry AS a_geom"
            a_params = [anchor["g"]]
            # Same-area test between two maps: intersection over union.
            denom = "ST_Area(ST_Union(footprint::geometry, a_geom))"
            material = q["material_type"] or (anchor["material_type"] if q["same_material"] else None)
            q = dict(q, material_type=material)
        elif q.get("bbox"):
            anchor_sql = "SELECT ST_MakeEnvelope(%s, %s, %s, %s, 4326) AS a_geom"
            a_params = list(q["bbox"])
            q = dict(q, bbox=None)
            # Area query: how much of the map lies inside the box.
            denom = "ST_Area(footprint::geometry)"
        else:
            n = q["near"]
            anchor_sql = "SELECT ST_Buffer(ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)::geometry AS a_geom"
            a_params = [n["lon"], n["lat"], n["radius_m"]]
            q = dict(q, near=None)
            denom = "ST_Area(footprint::geometry)"

        built = search_v2.build_where(q, groups, vis_sql, vis_params)
        if built is None:
            return {"items": [], "buckets": [], "total": 0, "anchor": q["mapid"]}
        clauses, params = built
        clauses.append("footprint IS NOT NULL")
        clauses.append("ST_Intersects(footprint::geometry, a_geom)")
        clauses.append(
            "ST_Area(ST_Intersection(footprint::geometry, a_geom)) >= %s * "
            "NULLIF(" + denom + ", 0)"
        )
        params.append(q["min_overlap"])
        base = (
            "FROM maps, (" + anchor_sql + ") AS anchor WHERE " + " AND ".join(clauses)
        )
        all_params = a_params + params
        cur.execute(
            "SELECT to_char(captured_at AT TIME ZONE %s, 'YYYY-MM-DD') AS day, COUNT(*) AS count "
            + base + " GROUP BY day ORDER BY day",
            [search_v2.LOCAL_TZ] + all_params,
        )
        buckets = [{"day": r["day"], "count": r["count"]} for r in cur.fetchall()]
        cur.execute(
            "SELECT " + _V2_COLUMNS + " " + base
            + " ORDER BY captured_at ASC NULLS LAST, id ASC LIMIT %s",
            all_params + [q["limit"]],
        )
        items = _v2_items(cur.fetchall(), groups)
    except Exception as e:
        conn.rollback()
        print("searchSeriesV2 failed: {}".format(e))
        raise
    return {
        "items": items,
        "buckets": buckets,
        "total": sum(b["count"] for b in buckets),
        "anchor": q["mapid"],
    }
