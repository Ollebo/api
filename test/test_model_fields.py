"""Model update parsing, no database needed. Run:  python3 test/test_model_fields.py

Covers the fields a conversion worker may report (dw migration 035), that bad
values are refused instead of written, and that the status subject puts the
space first.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "code"))

import model_fields as mf  # noqa: E402

failures = 0


def check(name, cond):
    global failures
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        failures += 1


SQUARE = {"type": "Polygon", "coordinates": [[[18, 59], [18.001, 59], [18.001, 59.001], [18, 59.001], [18, 59]]]}

# -- actions ---------------------------------------------------------------
check("old actions keep their status",
      mf.ACTION_TO_STATUS["makingModel"] == "processing"
      and mf.ACTION_TO_STATUS["ready"] == "ready" and mf.ACTION_TO_STATUS["error"] == "failed")
check("new actions processing/failed", mf.ACTION_TO_STATUS["processing"] == "processing"
      and mf.ACTION_TO_STATUS["failed"] == "failed")

# -- a full ready report ---------------------------------------------------
cols, fp, errs = mf.parse_model_update({
    "action": "ready", "modelid": "x", "kind": "glb", "entryFile": "models/s/m/v1/model.glb",
    "version": 1, "sourceFormat": "fbx", "origin": {"lon": 18.07, "lat": 59.33, "height": 12.5},
    "heading": 370, "scale": 0.001, "sourceCrs": "EPSG:3006", "heightRef": "RH2000",
    "footprint": SQUARE,
})
check("full report has no errors", errs == [])
check("camelCase maps to columns", cols["entry_file"] == "models/s/m/v1/model.glb"
      and cols["source_format"] == "fbx" and cols["source_crs"] == "EPSG:3006"
      and cols["height_ref"] == "RH2000")
check("origin becomes three columns", (cols["origin_lon"], cols["origin_lat"], cols["origin_height"]) == (18.07, 59.33, 12.5))
check("heading wraps to 0-360", cols["heading"] == 10.0)
check("scale kept", cols["scale"] == 0.001)
check("footprint is GeoJSON text", json.loads(fp)["type"] == "Polygon")

# -- snake_case too --------------------------------------------------------
cols, _, errs = mf.parse_model_update({"entry_file": "a/b.glb", "source_format": "obj"})
check("snake_case accepted", errs == [] and cols == {"entry_file": "a/b.glb", "source_format": "obj"})

# -- only what was sent ----------------------------------------------------
cols, fp, errs = mf.parse_model_update({"action": "processing", "modelid": "x"})
check("nothing sent, nothing written", cols == {} and fp is None and errs == [])
cols, _, _ = mf.parse_model_update({"origin": None, "error": None})
check("null clears origin and error", cols == {"origin_lon": None, "origin_lat": None, "origin_height": None, "error": None})
cols, _, errs = mf.parse_model_update({"origin": {"lon": 18, "lat": 59}})
check("origin without height", errs == [] and cols["origin_height"] is None)

# -- refused ---------------------------------------------------------------
for name, body, field in [
    ("unknown kind", {"kind": "pointcloud"}, "kind"),
    ("negative version", {"version": -1}, "version"),
    ("version as text", {"version": "2"}, "version"),
    ("version as bool", {"version": True}, "version"),
    ("lon out of range", {"origin": {"lon": 181, "lat": 59}}, "origin"),
    ("lat missing", {"origin": {"lon": 18}}, "origin"),
    ("origin as list", {"origin": [18, 59]}, "origin"),
    ("height as text", {"origin": {"lon": 18, "lat": 59, "height": "12"}}, "origin"),
    ("scale zero", {"scale": 0}, "scale"),
    ("scale NaN", {"scale": float("nan")}, "scale"),
    ("heading as text", {"heading": "north"}, "heading"),
    ("entryFile too long", {"entryFile": "x" * 501}, "entryFile"),
    ("entryFile empty", {"entryFile": ""}, "entryFile"),
    ("footprint a point", {"footprint": {"type": "Point", "coordinates": [18, 59]}}, "footprint"),
    ("footprint not closed", {"footprint": {"type": "Polygon", "coordinates": [[[18, 59], [18.1, 59], [18.1, 59.1], [18, 59.1]]]}}, "footprint"),
    ("footprint off the globe", {"footprint": {"type": "Polygon", "coordinates": [[[18, 95], [18.1, 95], [18.1, 96], [18, 95]]]}}, "footprint"),
    ("error as object", {"error": {"x": 1}}, "error"),
]:
    check("refused: " + name, mf.parse_model_update(body)[2] == [field])

cols, _, _ = mf.parse_model_update({"error": "x" * 5000})
check("long error is cut", len(cols["error"]) == mf.MAX_ERROR_LENGTH)
fp = mf.parse_footprint({"type": "Polygon", "coordinates": [[[18, 59, 10], [18.1, 59, 10], [18.1, 59.1, 10], [18, 59, 10]]]})
check("footprint heights dropped", json.loads(fp)["coordinates"][0][0] == [18, 59])

# -- status events ---------------------------------------------------------
check("subject puts the space first, lowercase",
      mf.status_subject("AAAA-1", "BBBB-2") == "models.status.aaaa-1.bbbb-2")
ev = mf.status_event("m1", "failed", {"error": "bad file", "kind": None})
check("event carries state only", ev == {"modelid": "m1", "status": "failed", "error": "bad file"})
ev = mf.status_event("m1", "ready", {"kind": "glb", "entry_file": "a/model.glb", "version": 2, "origin_lon": 18})
check("ready event", ev == {"modelid": "m1", "status": "ready", "kind": "glb", "entryFile": "a/model.glb", "version": 2})

print("\n{0} failure(s)".format(failures))
sys.exit(1 if failures else 0)
