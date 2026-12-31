"""What a worker may report about a 3D model, and how it is checked.

Pure functions, no database: parse_model_update() turns the PATCH body into
column values, so it can be tested without Postgres. The columns live in the dw
repo (migration 035_model_3d.sql).

A worker reports with an `action`:
    makingModel | processing   the job has started          -> status processing
    ready                      the converted file is stored -> status ready
    error | failed             the job failed               -> status failed

Field names are accepted in camelCase (what the workers send, like the existing
`originFile` and `modelID`) and in snake_case (the column names).
"""
import json
import math

ACTION_TO_STATUS = {
    "makingModel": "processing",
    "processing": "processing",
    "ready": "ready",
    "error": "failed",
    "failed": "failed",
}

KINDS = ("glb", "tileset")
MAX_ERROR_LENGTH = 2000

# body key(s) -> column, for plain text fields: (column, max length)
_TEXT_FIELDS = {
    "source_format": ("sourceFormat", 20),
    "entry_file": ("entryFile", 500),
    "source_crs": ("sourceCrs", 100),
    "height_ref": ("heightRef", 50),
}


def _pick(payload, snake, camel):
    """(present, value) for a field that may arrive under either name."""
    if camel in payload:
        return True, payload[camel]
    if snake in payload:
        return True, payload[snake]
    return False, None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _valid_ring(ring):
    if not isinstance(ring, list) or len(ring) < 4:
        return False
    for point in ring:
        if not isinstance(point, list) or len(point) < 2:
            return False
        lon, lat = _number(point[0]), _number(point[1])
        if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
            return False
    return ring[0][:2] == ring[-1][:2]


def parse_footprint(value):
    """A GeoJSON Polygon in WGS84 -> its JSON text, or None when it is not one."""
    if not isinstance(value, dict) or value.get("type") != "Polygon":
        return None
    rings = value.get("coordinates")
    if not isinstance(rings, list) or not rings or not all(_valid_ring(r) for r in rings):
        return None
    # Drop heights: the column is a 2D polygon.
    flat = [[[p[0], p[1]] for p in ring] for ring in rings]
    return json.dumps({"type": "Polygon", "coordinates": flat})


def parse_model_update(payload):
    """-> (columns, footprint, errors).

    `columns` maps column name -> value for every field the body carries
    (None clears it). `footprint` is GeoJSON text, or None when not sent.
    `errors` lists the fields that were sent but are not valid; when it is not
    empty nothing should be written.
    """
    columns = {}
    errors = []

    for column, (camel, limit) in _TEXT_FIELDS.items():
        present, value = _pick(payload, column, camel)
        if not present:
            continue
        if value is None:
            columns[column] = None
        elif isinstance(value, str) and 0 < len(value) <= limit:
            columns[column] = value
        else:
            errors.append(camel)

    if "kind" in payload:
        if payload["kind"] in KINDS:
            columns["kind"] = payload["kind"]
        else:
            errors.append("kind")

    if "version" in payload:
        v = payload["version"]
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2 ** 31:
            columns["version"] = v
        else:
            errors.append("version")

    # origin: {"lon": .., "lat": .., "height": ..}; height is optional.
    if "origin" in payload:
        origin = payload["origin"]
        if origin is None:
            columns.update(origin_lon=None, origin_lat=None, origin_height=None)
        elif isinstance(origin, dict):
            lon, lat = _number(origin.get("lon")), _number(origin.get("lat"))
            height = origin.get("height")
            ok = lon is not None and lat is not None and -180 <= lon <= 180 and -90 <= lat <= 90
            if height is not None and _number(height) is None:
                ok = False
            if ok:
                columns.update(
                    origin_lon=lon, origin_lat=lat,
                    origin_height=None if height is None else _number(height))
            else:
                errors.append("origin")
        else:
            errors.append("origin")

    if "heading" in payload:
        h = payload["heading"]
        if h is None:
            columns["heading"] = None
        elif _number(h) is not None:
            columns["heading"] = _number(h) % 360.0
        else:
            errors.append("heading")

    if "scale" in payload:
        s = payload["scale"]
        if s is None:
            columns["scale"] = None
        elif _number(s) is not None and _number(s) > 0:
            columns["scale"] = _number(s)
        else:
            errors.append("scale")

    footprint = None
    if "footprint" in payload and payload["footprint"] is not None:
        footprint = parse_footprint(payload["footprint"])
        if footprint is None:
            errors.append("footprint")

    if "error" in payload:
        e = payload["error"]
        if e is None:
            columns["error"] = None
        elif isinstance(e, str):
            columns["error"] = e[:MAX_ERROR_LENGTH]
        else:
            errors.append("error")

    return columns, footprint, errors


def status_subject(space_id, modelid):
    """NATS subject for a model's status changes. Space id first, as in
    events.private.<space>.<mission>, so a subscription can be limited to one
    space on the server side."""
    return "models.status.{0}.{1}".format(str(space_id).lower(), str(modelid).lower())


def status_event(modelid, status, columns):
    """The small record sent to browsers. Never file contents, only the state."""
    event = {"modelid": str(modelid), "status": status}
    for column, key in (("kind", "kind"), ("entry_file", "entryFile"),
                        ("version", "version"), ("error", "error")):
        if columns.get(column) is not None:
            event[key] = columns[column]
    return event
