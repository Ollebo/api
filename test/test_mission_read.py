"""Scoped mission-read checks that need no database. Run:  python3 test/test_mission_read.py

Covers request parsing (time range, paging, type), the visibility rule (anonymous
never widens past public; deleted never visible) and that non-members never learn
a mission's space_id.
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "code"))

import mission_read as mr  # noqa: E402

failures = 0


def check(name, cond):
    global failures
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        failures += 1


def raises(fn, exc=mr.BadRequest):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
S1 = "11111111-1111-1111-1111-111111111111"
S2 = "22222222-2222-2222-2222-222222222222"

# --- uuid
check("uuid canonicalised", mr.parse_uuid(S1.upper()) == S1)
check("non-uuid -> None", mr.parse_uuid("1 OR 1=1") is None)
check("None -> None", mr.parse_uuid(None) is None)

# --- events query
q = mr.parse_events_query({}, NOW)
check("default window is the last hour", q["to"] == NOW and q["from"] == NOW - datetime.timedelta(hours=1))
check("default limit/offset", q["limit"] == mr.DEFAULT_LIMIT and q["offset"] == 0 and q["type"] is None)
q = mr.parse_events_query({"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00+01:00"}, NOW)
check("Z and offset parsed to UTC", q["from"].tzinfo == UTC and q["to"] == datetime.datetime(2026, 12, 1, 23, 0, tzinfo=UTC))
q = mr.parse_events_query({"from": "2026-12-08T10:00:00"}, NOW)
check("naive means UTC", q["from"] == datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC))
check("from only: to defaults to now", q["to"] == NOW)
check("from >= to rejected", raises(lambda: mr.parse_events_query({"from": "2026-12-09T00:00:00Z", "to": "2026-12-08T00:00:00Z"}, NOW)))
check("range over cap rejected", raises(lambda: mr.parse_events_query({"from": "2026-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"}, NOW)))
check("range at cap accepted", mr.parse_events_query({"from": "2026-11-07T12:00:00Z"}, NOW)["from"] is not None)
check("garbage date rejected", raises(lambda: mr.parse_events_query({"from": "yesterday"}, NOW)))
check("empty type rejected", raises(lambda: mr.parse_events_query({"type": "  "}, NOW)))
check("long type rejected", raises(lambda: mr.parse_events_query({"type": "x" * 65}, NOW)))
check("type kept", mr.parse_events_query({"type": "picture"}, NOW)["type"] == "picture")
check("limit above cap rejected", raises(lambda: mr.parse_events_query({"limit": "100000"}, NOW)))
check("limit zero rejected", raises(lambda: mr.parse_events_query({"limit": "0"}, NOW)))
check("negative offset rejected", raises(lambda: mr.parse_events_query({"offset": "-1"}, NOW)))
check("non-numeric limit rejected", raises(lambda: mr.parse_events_query({"limit": "ten"}, NOW)))
check("list query defaults", mr.parse_list_query({}) == {"limit": mr.DEFAULT_LIMIT, "offset": 0})

# --- paging
check("page: more rows -> next", mr.page([1, 2, 3], 2, 10) == {"items": [1, 2], "next": 12})
check("page: last page -> no next", mr.page([1, 2], 2, 10) == {"items": [1, 2], "next": None})

# --- membership
check("member matches case-insensitively", mr.is_member([S1.upper()], S1))
check("non-member", not mr.is_member([S2], S1))
check("anonymous is never a member", not mr.is_member(None, S1) and not mr.is_member([], S1))
check("missing space_id is never a member", not mr.is_member([S1], None))

# --- visibility
sql, ps = mr.visibility_clause(None)
check("anonymous: public only, no params", "is_public = TRUE" in sql and "space_id" not in sql and ps == [])
check("anonymous: deleted hidden", "COALESCE(is_deleted, FALSE) = FALSE" in sql)
sql, ps = mr.visibility_clause([S1])
check("member: public OR own space", "is_public = TRUE OR space_id = ANY(%s::uuid[])" in sql and ps == [[S1]])
check("member: deleted still hidden", "COALESCE(is_deleted, FALSE) = FALSE AND" in sql)
check("empty groups behave like anonymous", mr.visibility_clause([]) == mr.visibility_clause(None))

# --- space_id disclosure
rows = mr.strip_foreign_space([{"id": 1, "space_id": S1}, {"id": 2, "space_id": S2}], [S1])
check("own space_id kept", rows[0]["space_id"] == S1)
check("foreign space_id removed", "space_id" not in rows[1])
check("ids stringified", rows[0]["id"] == "1")
rows = mr.strip_foreign_space([{"id": 3, "space_id": S1}], None)
check("anonymous never sees space_id", "space_id" not in rows[0])

print("\n{} failure(s)".format(failures))
sys.exit(1 if failures else 0)
