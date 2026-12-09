"""Search v2: request parsing and SQL building. Pure functions, no DB access, so
they can be tested without Postgres (see test/test_search_v2.py).

Python 3.9 compatible (prod image is python:3.9).

Visibility is NOT decided here. Callers pass in the clause from
db.postgis._visibility_clause(groups) and run rows through public_map_view.
"""
import datetime
import re
import uuid

LOCAL_TZ = "Europe/Stockholm"
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
MAX_TEXT = 200

SCOPES = ("all", "mine", "public")
ORDERS = ("captured_desc", "captured_asc", "relevance", "quality")
TIME_FIELDS = ("captured", "created")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SearchError(ValueError):
    """Bad client input -> HTTP 400."""


# --- time handling -------------------------------------------------------

def parse_when(value, name):
    """('date', 'YYYY-MM-DD') | ('aware', datetime) | ('local', 'YYYY-MM-DDTHH:MM:SS').

    - date only: a calendar day in Europe/Stockholm.
    - with offset / Z: an exact instant.
    - without offset: Europe/Stockholm wall clock (what <input type=datetime-local>
      produces).
    """
    if not isinstance(value, str) or not value.strip():
        raise SearchError("{} must be an ISO date or date-time string".format(name))
    v = value.strip()
    if _DATE_RE.match(v):
        try:
            datetime.date.fromisoformat(v)
        except ValueError:
            raise SearchError("{} is not a valid date".format(name))
        return ("date", v)
    iso = v[:-1] + "+00:00" if v.endswith(("Z", "z")) else v
    try:
        dt = datetime.datetime.fromisoformat(iso.replace(" ", "T", 1))
    except ValueError:
        raise SearchError("{} is not a valid ISO date-time".format(name))
    if dt.tzinfo is not None:
        return ("aware", dt)
    return ("local", dt.replace(microsecond=0).isoformat())


def _time_col(time_field):
    if time_field == "created":
        # maps.created_at is timestamp WITHOUT time zone, written as UTC.
        return "(created_at AT TIME ZONE 'UTC')"
    return "captured_at"


def time_clause(col, kind, when, is_to):
    """SQL + params bounding `col` (a timestamptz expression)."""
    tz = LOCAL_TZ
    k, v = when
    if k == "date":
        if is_to:  # whole day inclusive
            return ("{} < ((%s::date + 1)::timestamp AT TIME ZONE '{}')".format(col, tz), [v])
        return ("{} >= (%s::date)::timestamp AT TIME ZONE '{}'".format(col, tz), [v])
    if k == "local":
        op = "<=" if is_to else ">="
        return ("{} {} (%s::timestamp AT TIME ZONE '{}')".format(col, op, tz), [v])
    op = "<=" if is_to else ">="
    return ("{} {} %s".format(col, op), [v])


# --- request parsing -----------------------------------------------------

def _opt_str(payload, key):
    v = payload.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise SearchError("{} must be a string".format(key))
    v = v.strip()
    if len(v) > MAX_TEXT:
        raise SearchError("{} is too long".format(key))
    return v or None


def _num(v, name, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise SearchError("{} must be a number".format(name))
    if not (lo <= v <= hi):
        raise SearchError("{} out of range".format(name))
    return float(v)


def _bbox(v):
    if v is None:
        return None
    if not (isinstance(v, (list, tuple)) and len(v) == 4):
        raise SearchError("bbox must be [west, south, east, north]")
    w = _num(v[0], "bbox west", -180, 180)
    s = _num(v[1], "bbox south", -90, 90)
    e = _num(v[2], "bbox east", -180, 180)
    n = _num(v[3], "bbox north", -90, 90)
    if w >= e or s >= n:
        raise SearchError("bbox must have west < east and south < north")
    return [w, s, e, n]


def _near(v):
    if v is None:
        return None
    if not isinstance(v, dict):
        raise SearchError("near must be {lon, lat, radius_m}")
    return {
        "lon": _num(v.get("lon"), "near.lon", -180, 180),
        "lat": _num(v.get("lat"), "near.lat", -90, 90),
        "radius_m": _num(v.get("radius_m", 1000), "near.radius_m", 1, 500000),
    }


def _int(v, name, lo, hi, default):
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int):
        raise SearchError("{} must be an integer".format(name))
    if not (lo <= v <= hi):
        raise SearchError("{} out of range".format(name))
    return v


def _space_ids(v):
    """Optional narrowing list for scope=mine. It can only shrink the caller's own
    spaces (build_where intersects it with the token's groups), never widen."""
    if v in (None, ""):
        return None
    if not isinstance(v, list) or len(v) > 50:
        raise SearchError("space_ids must be a list of at most 50 space ids")
    out = []
    for item in v:
        try:
            out.append(str(uuid.UUID(str(item))))
        except (ValueError, AttributeError):
            raise SearchError("space_ids must contain space UUIDs")
    return out


def _common(payload):
    if not isinstance(payload, dict):
        raise SearchError("body must be a JSON object")
    scope = payload.get("scope", "all")
    if scope not in SCOPES:
        raise SearchError("scope must be one of {}".format("|".join(SCOPES)))
    time_field = payload.get("time_field", "captured")
    if time_field not in TIME_FIELDS:
        raise SearchError("time_field must be one of {}".format("|".join(TIME_FIELDS)))
    q = {
        "scope": scope,
        "time_field": time_field,
        "from": None,
        "to": None,
        "bbox": _bbox(payload.get("bbox")),
        "near": _near(payload.get("near")),
        "material_type": _opt_str(payload, "material_type"),
        "min_quality": None,
        "space_ids": _space_ids(payload.get("space_ids")),
    }
    if payload.get("from") not in (None, ""):
        q["from"] = parse_when(payload.get("from"), "from")
    if payload.get("to") not in (None, ""):
        q["to"] = parse_when(payload.get("to"), "to")
    if payload.get("min_quality") is not None:
        q["min_quality"] = int(_num(payload.get("min_quality"), "min_quality", 0, 100))
    if q["bbox"] and q["near"]:
        raise SearchError("use either bbox or near, not both")
    return q


def parse_search(payload):
    q = _common(payload)
    order = payload.get("order", "captured_desc")
    if order not in ORDERS:
        raise SearchError("order must be one of {}".format("|".join(ORDERS)))
    q.update({
        "q": _opt_str(payload, "q"),
        "name": _opt_str(payload, "name"),
        "tags": _opt_str(payload, "tags"),
        "order": order,
        "limit": _int(payload.get("limit"), "limit", 1, MAX_LIMIT, DEFAULT_LIMIT),
        "offset": _int(payload.get("offset"), "offset", 0, 10 ** 7, 0),
    })
    if order == "relevance" and not q["q"]:
        raise SearchError("order=relevance needs q")
    return q


def parse_series(payload):
    q = _common(payload)
    mapid = payload.get("mapid")
    if mapid is not None:
        try:
            mapid = str(uuid.UUID(str(mapid)))
        except ValueError:
            raise SearchError("mapid must be a UUID")
    if mapid is None and not (q["bbox"] or q["near"]):
        raise SearchError("give mapid, bbox or near")
    overlap = payload.get("min_overlap", 0.5)
    q.update({
        "mapid": mapid,
        "min_overlap": _num(overlap, "min_overlap", 0.0, 1.0),
        "limit": _int(payload.get("limit"), "limit", 1, MAX_LIMIT, MAX_LIMIT),
        "same_material": payload.get("same_material", True) is not False,
    })
    return q


# --- SQL building --------------------------------------------------------

def like_pattern(text):
    esc = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%{}%".format(esc)


def build_where(q, groups, vis_sql, vis_params):
    """Shared WHERE for search and series. Returns (clauses, params) or None when
    the result is provably empty (scope=mine without any space)."""
    clauses = ["status = %s"]
    params = ["ready"]

    scope = q["scope"]
    if scope == "mine":
        own = list(groups or [])
        if q.get("space_ids") is not None:
            wanted = set(q["space_ids"])
            own = [g for g in own if str(g).lower() in wanted]
        if not own:
            return None
        clauses.append("space_id = ANY(%s::uuid[])")
        params.append(own)
    elif scope == "public":
        clauses.append("publish_status = %s")
        params.append("public")
    else:
        clauses.append(vis_sql)
        params.extend(vis_params)
    if scope != "mine":
        # public_map_view drops other spaces' rows without a coarse public
        # render; keep COUNT(*) and paging consistent with what is returned.
        clauses.append("(public_tilesurl IS NOT NULL OR space_id = ANY(%s::uuid[]))")
        params.append(list(groups or []))

    col = _time_col(q["time_field"])
    for key, is_to in (("from", False), ("to", True)):
        if q.get(key):
            sql, ps = time_clause(col, q["time_field"], q[key], is_to)
            clauses.append(sql)
            params.extend(ps)

    if q.get("material_type"):
        clauses.append("material_type = %s")
        params.append(q["material_type"])
    if q.get("min_quality") is not None:
        clauses.append("quality_score >= %s")
        params.append(q["min_quality"])

    fp = "footprint"
    if q.get("bbox"):
        clauses.append("ST_Intersects({}, ST_MakeEnvelope(%s, %s, %s, %s, 4326)::geography)".format(fp))
        params.extend(q["bbox"])
    if q.get("near"):
        n = q["near"]
        clauses.append("ST_DWithin({}, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)".format(fp))
        params.extend([n["lon"], n["lat"], n["radius_m"]])
    return clauses, params


def build_search(q, groups, vis_sql, vis_params):
    """-> (where_sql, params, order_sql, order_params) or None for an empty result."""
    built = build_where(q, groups, vis_sql, vis_params)
    if built is None:
        return None
    clauses, params = built

    if q.get("q"):
        pat = like_pattern(q["q"])
        clauses.append("(name ILIKE %s OR tags ILIKE %s)")
        params.extend([pat, pat])
    if q.get("name"):
        clauses.append("name ILIKE %s")
        params.append(like_pattern(q["name"]))
    if q.get("tags"):
        clauses.append("tags ILIKE %s")
        params.append(like_pattern(q["tags"]))

    order_params = []
    order = q["order"]
    if order == "captured_asc":
        order_sql = "captured_at ASC NULLS LAST, id ASC"
    elif order == "quality":
        order_sql = "quality_score DESC NULLS LAST, captured_at DESC NULLS LAST, id DESC"
    elif order == "relevance":
        order_sql = "GREATEST(similarity(name, %s), similarity(COALESCE(tags, ''), %s)) DESC, captured_at DESC NULLS LAST, id DESC"
        order_params = [q["q"], q["q"]]
    else:
        order_sql = "captured_at DESC NULLS LAST, id DESC"
    return " WHERE " + " AND ".join(clauses), params, order_sql, order_params


# --- map-maker write path ------------------------------------------------

def footprint_geojson(map_data):
    """Polygon GeoJSON for maps.footprint from map-maker's mapData, or None.

    Prefers mapData.footprint (a Polygon), falls back to theBoundingBoxAsWGS84
    ([[west, north], [east, south]]).
    """
    if not isinstance(map_data, dict):
        return None
    fp = map_data.get("footprint")
    if isinstance(fp, dict) and fp.get("type") == "Polygon" and fp.get("coordinates"):
        return fp
    bb = map_data.get("theBoundingBoxAsWGS84")
    try:
        (w, n), (e, s) = bb
        w, n, e, s = float(w), float(n), float(e), float(s)
    except (TypeError, ValueError):
        return None
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        return None
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def capture_date(map_data):
    """mapData.captureDate (YYYY-MM-DD...) as 'YYYY-MM-DD', else None."""
    if not isinstance(map_data, dict):
        return None
    raw = map_data.get("captureDate")
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    day = raw[:10]
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return None
    return day
