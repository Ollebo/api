"""Space-scoped READ endpoints for missions, mission history and pictures.

These exist for clients (the MCP server, dashboards) that must only see what the
caller's Keycloak `groups` allow. The legacy `GET /missions/` and
`GET /mission/<id>` are unauthenticated and unscoped; they stay untouched for
existing callers, and new code should use the `/v2/...` routes in start.py.

Parsing and shaping live here (pure, no DB) so they can be tested without
Postgres. SQL lives in db/postgis.py.
"""
import datetime
import uuid

DEFAULT_WINDOW_MINUTES = 60
MAX_RANGE_DAYS = 31
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000
MAX_OFFSET = 10_000_000
MAX_TYPE_LEN = 64


class BadRequest(ValueError):
    pass


def parse_uuid(value):
    """Canonical lowercase UUID string, or None when `value` is not a UUID."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def _parse_instant(name, raw):
    """ISO-8601 instant. A missing offset means UTC (events are stamped in UTC)."""
    if not isinstance(raw, str) or not raw.strip():
        raise BadRequest("{} must be an ISO-8601 date-time".format(name))
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise BadRequest("{} must be an ISO-8601 date-time".format(name))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _parse_int(name, raw, default, lo, hi):
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise BadRequest("{} must be an integer".format(name))
    if value < lo or value > hi:
        raise BadRequest("{} must be between {} and {}".format(name, lo, hi))
    return value


def parse_events_query(args, now=None):
    """Validate ?from=&to=&type=&limit=&offset= for mission history.

    With neither bound the window is the last DEFAULT_WINDOW_MINUTES. The range is
    capped so a single call can never scan the whole hypertable.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    raw_to, raw_from = args.get("to"), args.get("from")
    end = _parse_instant("to", raw_to) if raw_to else now
    start = (_parse_instant("from", raw_from) if raw_from
             else end - datetime.timedelta(minutes=DEFAULT_WINDOW_MINUTES))
    if start >= end:
        raise BadRequest("from must be earlier than to")
    if end - start > datetime.timedelta(days=MAX_RANGE_DAYS):
        raise BadRequest("time range is limited to {} days".format(MAX_RANGE_DAYS))

    etype = args.get("type")
    if etype is not None:
        etype = etype.strip()
        if not etype or len(etype) > MAX_TYPE_LEN:
            raise BadRequest("type must be 1-{} characters".format(MAX_TYPE_LEN))

    return {
        "from": start,
        "to": end,
        "type": etype,
        "limit": _parse_int("limit", args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT),
        "offset": _parse_int("offset", args.get("offset"), 0, 0, MAX_OFFSET),
    }


def parse_list_query(args):
    return {
        "limit": _parse_int("limit", args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT),
        "offset": _parse_int("offset", args.get("offset"), 0, 0, MAX_OFFSET),
    }


def is_member(groups, space_id):
    """True when `space_id` is one of the caller's authorized spaces."""
    if not groups or not space_id:
        return False
    return str(space_id).lower() in {str(g).lower() for g in groups}


def page(rows, limit, offset):
    """Wrap rows fetched with limit+1 into {items, next}."""
    has_more = len(rows) > limit
    return {"items": rows[:limit], "next": offset + limit if has_more else None}


def visibility_clause(groups):
    """SQL fragment + params for which missions a caller may list/read.

    `groups` are validated canonical UUIDs from jwt_auth.get_auth_context, so the
    `::uuid[]` cast is safe. Deleted missions are never visible. Anonymous callers
    (no groups) see public missions only.
    """
    base = "COALESCE(is_deleted, FALSE) = FALSE"
    if not groups:
        return (base + " AND is_public = TRUE", [])
    return (base + " AND (is_public = TRUE OR space_id = ANY(%s::uuid[]))", [list(groups)])


def strip_foreign_space(rows, groups):
    """Stringify ids; non-members of a mission's space do not learn its space_id."""
    for row in rows:
        row["id"] = str(row["id"])
        sid = str(row["space_id"]) if row.get("space_id") is not None else None
        if sid and is_member(groups, sid):
            row["space_id"] = sid
        else:
            row.pop("space_id", None)
    return rows
