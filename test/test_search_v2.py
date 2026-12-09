"""Search v2 checks that need no database. Run:  python3 test/test_search_v2.py

Covers request parsing, date/time semantics, SQL building (visibility is always
present, scope=mine never widens), the map-maker write helpers, and the auth
matrix (anonymous / Keycloak JWT / per-space API key / admin key rejected).
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "code"))

# jwt_auth imports PyJWT and db.redisCache (redis, connects at import): stub when
# the test box lacks them. The JWT path itself is replaced below.
try:
    import jwt  # noqa: F401
    from jwt.algorithms import ECAlgorithm, RSAAlgorithm  # noqa: F401
except ImportError:
    m = types.ModuleType("jwt")
    m.PyJWTError = Exception
    alg = types.ModuleType("jwt.algorithms")
    alg.ECAlgorithm = alg.RSAAlgorithm = object
    sys.modules["jwt"], sys.modules["jwt.algorithms"] = m, alg
rc = types.ModuleType("db.redisCache")
rc.client = None
sys.modules.setdefault("db", types.ModuleType("db"))
sys.modules["db.redisCache"] = rc

import search_v2 as sv  # noqa: E402
import search_auth  # noqa: E402
from jwt_auth import JwtError  # noqa: E402

failures = 0


def check(name, cond):
    global failures
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        failures += 1


def raises(fn, exc):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


VIS = ("(publish_status = %s OR space_id = ANY(%s::uuid[]))", ["public", ["s1"]])
ANON = ("publish_status = %s", ["public"])
S1 = "11111111-1111-1111-1111-111111111111"

# --- dates
check("date-only", sv.parse_when("2026-12-01", "from") == ("date", "2026-12-01"))
check("Z is aware", sv.parse_when("2026-12-01T06:30:00Z", "from")[0] == "aware")
check("offset is aware", sv.parse_when("2026-12-01T06:30:00+01:00", "from")[0] == "aware")
check("naive is local", sv.parse_when("2026-12-01T06:30", "from") == ("local", "2026-12-01T06:30:00"))
check("space separator", sv.parse_when("2026-12-01 06:30", "from")[0] == "local")
check("bad date rejected", raises(lambda: sv.parse_when("2026-13-45", "from"), sv.SearchError))
check("garbage rejected", raises(lambda: sv.parse_when("yesterday", "from"), sv.SearchError))
check("non-string rejected", raises(lambda: sv.parse_when(5, "from"), sv.SearchError))

sql, ps = sv.time_clause("captured_at", "captured", ("date", "2026-12-01"), True)
check("date `to` is the whole day (exclusive next midnight)", "< ((%s::date + 1)" in sql and "Europe/Stockholm" in sql and ps == ["2026-12-01"])
sql, ps = sv.time_clause("captured_at", "captured", ("date", "2026-12-01"), False)
check("date `from` is local midnight", ">= (%s::date)::timestamp AT TIME ZONE" in sql)
sql, ps = sv.time_clause("captured_at", "captured", sv.parse_when("2026-12-01T06:30:00Z", "to"), True)
check("aware `to` is inclusive instant", sql == "captured_at <= %s")

# --- parsing
q = sv.parse_search({})
check("defaults", q["scope"] == "all" and q["limit"] == 100 and q["order"] == "captured_desc" and q["time_field"] == "captured")
for bad in ({"scope": "x"}, {"limit": 0}, {"limit": 501}, {"limit": "5"}, {"offset": -1}, {"order": "x"},
            {"order": "relevance"}, {"bbox": [1, 2, 3]}, {"bbox": [10, 0, 5, 1]}, {"bbox": [0, 0, 1, 100]},
            {"bbox": [0, 0, 1, 1], "near": {"lon": 1, "lat": 1}}, {"near": {"lon": 500, "lat": 0}},
            {"q": 5}, {"q": "x" * 500}, {"min_quality": 101}, {"time_field": "x"}):
    check("rejects {}".format(bad), raises(lambda b=bad: sv.parse_search(b), sv.SearchError))
check("non-object body rejected", raises(lambda: sv.parse_search([1]), sv.SearchError))
check("series needs anchor", raises(lambda: sv.parse_series({}), sv.SearchError))
check("series bad uuid", raises(lambda: sv.parse_series({"mapid": "nope"}), sv.SearchError))
check("series ok", sv.parse_series({"mapid": S1})["min_overlap"] == 0.5)

# --- SQL: visibility always applied; mine never widens
q = sv.parse_search({"q": "100%_x"})
where, params, order, _ = sv.build_search(q, [S1], *VIS)
check("visibility clause present", VIS[0] in where)
check("only ready maps", "status = %s" in where and "ready" in params)
check("LIKE wildcards escaped", "%100\\%\\_x%" in params)
check("values are parameters, not inlined", "100" not in where)
check("order by captured desc", order.startswith("captured_at DESC"))
check("scope=mine without spaces is empty", sv.build_search(sv.parse_search({"scope": "mine"}), None, *ANON) is None)
where, params, _, _ = sv.build_search(sv.parse_search({"scope": "mine"}), [S1], *VIS)
check("scope=mine filters by space", "space_id = ANY(%s::uuid[])" in where and [S1] in params and "public" not in params)
S2 = "22222222-2222-2222-2222-222222222222"
S3 = "33333333-3333-3333-3333-333333333333"
w, p, _, _ = sv.build_search(sv.parse_search({"scope": "mine", "space_ids": [S1]}), [S1, S2], *VIS)
check("space_ids narrows mine to one space", [S1] in p and [S1, S2] not in p)
check("space_ids is case-insensitive", sv.build_search(sv.parse_search({"scope": "mine", "space_ids": [S1.upper()]}), [S1, S2], *VIS) is not None)
check("space_ids cannot widen beyond the token", sv.build_search(sv.parse_search({"scope": "mine", "space_ids": [S3]}), [S1, S2], *VIS) is None)
check("space_ids with no memberships is empty", sv.build_search(sv.parse_search({"scope": "mine", "space_ids": [S1]}), None, *ANON) is None)
check("no space_ids keeps all own spaces", [S1, S2] in sv.build_search(sv.parse_search({"scope": "mine"}), [S1, S2], *VIS)[1])
for bad in ("x", ["nope"], [1], list(range(51))):
    try:
        sv.parse_search({"space_ids": bad}); ok = False
    except sv.SearchError:
        ok = True
    check("bad space_ids {!r} -> 400".format(str(bad)[:20]), ok)
where, params, _, _ = sv.build_search(sv.parse_search({"scope": "public"}), [S1], *VIS)
check("scope=public only public", "publish_status = %s" in where and "public" in params and VIS[0] not in where)
where, params, _, _ = sv.build_search(sv.parse_search({"scope": "all"}), None, *ANON)
check("anonymous: public only, no private spaces", "public_tilesurl IS NOT NULL" in where and [] in params)
q = sv.parse_search({"bbox": [17, 59, 18, 60], "from": "2026-12-01", "to": "2026-12-08", "material_type": "orthophoto", "min_quality": 50, "order": "relevance", "q": "farm"})
where, params, order, op = sv.build_search(q, [S1], *VIS)
check("bbox/time/material/quality clauses", all(x in where for x in ("ST_Intersects", "captured_at >=", "captured_at <", "material_type = %s", "quality_score >= %s")))
check("relevance order params", "similarity" in order and op == ["farm", "farm"])
check("placeholder count == params", where.count("%s") == len(params))
q = sv.parse_search({"time_field": "created", "from": "2026-12-01"})
where, _, _, _ = sv.build_search(q, None, *ANON)
check("created uses created_at as UTC", "(created_at AT TIME ZONE 'UTC')" in where)

# --- map-maker write helpers
poly = {"type": "Polygon", "coordinates": [[[17, 59], [17.1, 59], [17.1, 59.1], [17, 59]]]}
check("footprint prefers polygon", sv.footprint_geojson({"footprint": poly}) == poly)
g = sv.footprint_geojson({"theBoundingBoxAsWGS84": [[17, 59.1], [17.1, 59]]})
check("footprint from bbox", g["coordinates"][0][0] == [17.0, 59.0] and g["coordinates"][0][2] == [17.1, 59.1])
check("footprint junk -> None", sv.footprint_geojson({"theBoundingBoxAsWGS84": "x"}) is None and sv.footprint_geojson(None) is None)
check("footprint bad bbox -> None", sv.footprint_geojson({"theBoundingBoxAsWGS84": [[10, 0], [5, 1]]}) is None)
check("capture_date", sv.capture_date({"captureDate": "2025-06-01T10:00:00"}) == "2025-06-01")
check("capture_date junk", sv.capture_date({"captureDate": "soon"}) is None and sv.capture_date({}) is None)

# --- auth matrix
KEYS = {"good-space-key": S1}
lookup = KEYS.get
search_auth.get_auth_context = lambda h: ["jwt-group"]  # JWT verification is jwt_auth's job
JWT = "aaa.bbb.ccc"


def auth(headers):
    return search_auth.resolve_search_auth(lambda k: headers.get(k), lookup)


check("anonymous", auth({}) == (None, "anonymous"))
search_auth.get_auth_context_for_token = lambda t: ["cookie-group"] if t == JWT else (_ for _ in ()).throw(JwtError("expired"))


def auth_cookie(headers, cookies):
    return search_auth.resolve_search_auth(lambda k: headers.get(k), lookup, cookies_get=cookies.get)


check("cookie JWT", auth_cookie({}, {"access_token": JWT}) == (["cookie-group"], "cookie"))
check("bad cookie -> anonymous, not 401", auth_cookie({}, {"access_token": "xx.yy.zz"}) == (None, "anonymous"))
check("non-JWT cookie ignored", auth_cookie({}, {"access_token": "plain"}) == (None, "anonymous"))
check("header beats cookie", auth_cookie({"X-Api-Key": "good-space-key"}, {"access_token": JWT})[1] == "api_key")
check("no cookie jar still anonymous", auth({}) == (None, "anonymous"))
check("jwt bearer", auth({"Authorization": "Bearer " + JWT}) == (["jwt-group"], "jwt"))
check("X-Api-Key", auth({"X-Api-Key": "good-space-key"}) == ([S1], "api_key"))
check("Bearer api key", auth({"Authorization": "Bearer good-space-key"}) == ([S1], "api_key"))
check("jwt wins over api key", auth({"Authorization": "Bearer " + JWT, "X-Api-Key": "good-space-key"})[1] == "jwt")
check("unknown key -> 401", raises(lambda: auth({"X-Api-Key": "nope"}), JwtError))
check("unknown bearer key -> 401", raises(lambda: auth({"Authorization": "Bearer nope"}), JwtError))
os.environ["API_KEY"] = "admin-secret"
check("admin API_KEY is not a read credential", raises(lambda: auth({"X-Api-Key": "admin-secret"}), JwtError))
check("Basic scheme -> 401 (as before)", raises(lambda: auth({"Authorization": "Basic abc"}), JwtError))
check("empty bearer -> 401 (as before)", raises(lambda: auth({"Authorization": "Bearer "}), JwtError))

print("\n{} failure(s)".format(failures))
sys.exit(1 if failures else 0)
