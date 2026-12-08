import hashlib
import json
import os
import redis

import map_metrics

_VALID_TTL = 3600
_INVALID_TTL = 600
_KEY_PREFIX = "mission_valid:"

# v2 prefix: the cached record shape changed from {…,is_private} to {…,is_public};
# bumping the prefix drops stale entries from the prior build instead of reading
# them back (missing is_public -> wrongly treated as non-public) until TTL expiry.
_MISSION_PREFIX = "mission_meta_v2:"
# Short TTLs: `is_public` (and space_id) live in the DB and can change out from
# under us (e.g. a dw-side mission re-provision). Keep the cache brief so a
# visibility flip propagates in ~2 min instead of lingering for an hour, at the
# cost of an occasional cheap indexed re-read.
_MISSION_TTL = 120
_MISSION_MISS_TTL = 60

_SPACE_KEY_PREFIX = "space_key:"
_SPACE_KEY_TTL = 300
_SPACE_KEY_MISS_TTL = 60
# key -> space_id, for API-token auth on search. The cache key is a SHA-256 of
# the token so the secret itself is never a Redis key.
_SPACE_BY_KEY_PREFIX = "space_by_key:"

try:
    client = redis.Redis(
        host=os.environ.get("REDIS_HOST", "redis"),
        port=int(os.environ.get("REDIS_PORT", "6379")),
        password=os.environ.get("REDIS_PASSWORD") or None,
        socket_connect_timeout=1,
        socket_timeout=1,
        decode_responses=True,
    )
except Exception as e:
    print("ERROR: Could not init Redis client: {}".format(e))
    client = None


def getMissionValidity(mission_id):
    if client is None:
        return None
    try:
        v = client.get(_KEY_PREFIX + str(mission_id))
    except Exception as e:
        print("Redis GET failed: {}".format(e))
        return None
    if v is None:
        return None
    return v == "1"


def setMissionValidity(mission_id, valid):
    if client is None:
        return
    try:
        ttl = _VALID_TTL if valid else _INVALID_TTL
        client.set(_KEY_PREFIX + str(mission_id), "1" if valid else "0", ex=ttl)
    except Exception as e:
        print("Redis SET failed: {}".format(e))


# Resolved-mission cache. Stores the visibility-relevant fields
# ({id, space_id, is_public}) as JSON so ingest and read-auth don't re-query
# Postgres per event/stream. Empty string is a cached-miss sentinel (mission
# absent) so unknown ids don't hammer the DB.
def getCachedMission(key):
    """Return the cached mission dict, "" for a cached miss, or None if unknown."""
    if client is None:
        return None
    try:
        v = client.get(_MISSION_PREFIX + str(key))
    except Exception as e:
        print("Redis GET failed: {}".format(e))
        map_metrics.CACHE_REQUESTS.labels("mission", "error").inc()
        return None
    if v is None:
        map_metrics.CACHE_REQUESTS.labels("mission", "miss").inc()
        return None
    # A cached "no such mission" is still an answer from the cache.
    map_metrics.CACHE_REQUESTS.labels("mission", "hit").inc()
    if v == "":
        return ""
    try:
        return json.loads(v)
    except ValueError:
        return None


def setCachedMission(key, mission):
    if client is None:
        return
    try:
        ttl = _MISSION_TTL if mission else _MISSION_MISS_TTL
        payload = json.dumps(mission, default=str) if mission else ""
        client.set(_MISSION_PREFIX + str(key), payload, ex=ttl)
    except Exception as e:
        print("Redis SET failed: {}".format(e))


# Per-space API key cache.
# Stored plaintext (internal Redis, short TTL); revisit if Redis ever leaves the
# private network. Empty string is a sentinel for cached miss (space row absent
# or space.key NULL) so we don't re-query Postgres on every unauthorized request.
def getCachedSpaceKey(space_id):
    if client is None:
        return None
    try:
        v = client.get(_SPACE_KEY_PREFIX + str(space_id))
    except Exception as e:
        print("Redis GET failed: {}".format(e))
        map_metrics.CACHE_REQUESTS.labels("space_key", "error").inc()
        return None
    map_metrics.CACHE_REQUESTS.labels("space_key", "miss" if v is None else "hit").inc()
    return v


def setCachedSpaceKey(space_id, key):
    if client is None:
        return
    try:
        ttl = _SPACE_KEY_TTL if key else _SPACE_KEY_MISS_TTL
        client.set(_SPACE_KEY_PREFIX + str(space_id), key or "", ex=ttl)
    except Exception as e:
        print("Redis SET failed: {}".format(e))


def getCachedSpaceByKey(key):
    """space_id for an API key; "" is a cached miss; None means not cached."""
    if client is None:
        return None
    try:
        v = client.get(_SPACE_BY_KEY_PREFIX + hashlib.sha256(key.encode()).hexdigest())
    except Exception as e:
        print("Redis GET failed: {}".format(e))
        return None
    return v


def setCachedSpaceByKey(key, space_id):
    if client is None:
        return
    try:
        ttl = _SPACE_KEY_TTL if space_id else _SPACE_KEY_MISS_TTL
        client.set(_SPACE_BY_KEY_PREFIX + hashlib.sha256(key.encode()).hexdigest(), space_id or "", ex=ttl)
    except Exception as e:
        print("Redis SET failed: {}".format(e))
