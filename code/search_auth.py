"""Caller identity for the read-only search endpoints.

Three ways in, all producing the same thing: a list of space ids (`groups`) that
feeds db.postgis._visibility_clause / public_map_view unchanged.

1. `Authorization: Bearer <Keycloak JWT>`  -> `groups` claim (jwt_auth).
2. API token: a per-space key (`space.key`), sent as `X-Api-Key: <key>` or as
   `Authorization: Bearer <key>` (anything that is not a 3-part JWT).
   Grants read access to that ONE space plus public maps. Read-only.
3. Nothing -> anonymous (public maps only).

The server-wide admin `API_KEY` is deliberately NOT accepted here: it would
read every space.
"""
from jwt_auth import JwtError, get_auth_context, _extract_bearer


def _is_jwt(token):
    return token.count(".") == 2


def resolve_search_auth(headers_get, lookup_space=None):
    """-> (groups, via). `groups` is None for anonymous, else a list of space ids.
    `via` is 'anonymous' | 'jwt' | 'api_key'. Raises JwtError (-> 401) on a bad
    credential."""
    if lookup_space is None:
        lookup_space = _lookup_space

    bearer = _extract_bearer(headers_get)  # JwtError on malformed header
    if bearer is not None and _is_jwt(bearer):
        return get_auth_context(headers_get), "jwt"

    token = bearer if bearer is not None else (headers_get("X-Api-Key") or "").strip() or None
    if token is None:
        return None, "anonymous"

    space_id = lookup_space(token)
    if not space_id:
        raise JwtError("unknown api key")
    return [str(space_id).lower()], "api_key"


def _lookup_space(key):
    # Imported lazily: db.postgis opens a connection at import time.
    from db.postgis import getSpaceIdByKey
    from db.redisCache import getCachedSpaceByKey, setCachedSpaceByKey

    cached = getCachedSpaceByKey(key)
    if cached is not None:
        return cached or None
    space_id = getSpaceIdByKey(key)
    setCachedSpaceByKey(key, space_id)
    return space_id
