from db.postgis import updateModelDataDb, getModelsDb
from db.natsQue import addToNats
from flask import jsonify
import datetime

from model_fields import ACTION_TO_STATUS, parse_model_update, status_event, status_subject


_KNOWN_ACTIONS = tuple(ACTION_TO_STATUS)


def _validate_post(payload):
    if not isinstance(payload, dict):
        return ["<body>"]
    missing = [k for k in ("modelid", "action") if not payload.get(k)]
    if missing:
        return missing
    action = payload["action"]
    if action not in _KNOWN_ACTIONS:
        return ["action(unknown:{})".format(action)]
    # A finished model must say which file to open: the copied upload
    # (originFile, the old flow) or the converted one (entryFile).
    if action == "ready" and not (
            payload.get("originFile") or payload.get("originfile")
            or payload.get("entryFile") or payload.get("entry_file")):
        return ["originFile"]
    # Fields that were sent but are not valid (bad kind, origin, footprint...).
    return parse_model_update(payload)[2]


def _publish_status(payload, result):
    """Tell open browsers that a model changed state.

    The database is the truth: a lost event only means the member sees the new
    status at the next reload. So a NATS failure never fails the worker's PATCH.
    Only the state is sent, never file contents.
    """
    space_id = result.pop("space_id", None) if isinstance(result, dict) else None
    if not space_id or result.get("data") != "saved":
        return
    try:
        columns = parse_model_update(payload)[0]
        addToNats(status_subject(space_id, result["modelid"]),
                  status_event(result["modelid"], result["status"], columns))
    except Exception as e:
        print("WARN model status publish failed: modelid={} err={}".format(result.get("modelid"), e))


def models(payload, request, groups=None):
    print(request.method)

    # The map-maker worker copies the model file into the public/private bucket
    # and reports the result via PATCH /models/<modelid>. POST is the same path.
    if request.method in ("POST", "PATCH"):
        if payload is None:
            print("ERROR {} /models/ bad payload: missing=['<body>']".format(request.method))
            return jsonify({"error": "missing body", "missing": ["<body>"]}), 400
        payload["recordtime"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        missing = _validate_post(payload)
        if missing:
            print("ERROR {} /models/ bad payload: missing={} modelid={} action={} keys={}".format(
                request.method, missing, payload.get("modelid"), payload.get("action"), sorted(payload.keys())
            ))
            return jsonify({"error": "invalid payload", "missing": missing}), 400
        try:
            result = updateModelDataDb(payload, "model")
            _publish_status(payload, result)
            return result
        except Exception as e:
            print("ERROR {} /models/ db error: modelid={} err={}".format(request.method, payload.get("modelid"), e))
            return jsonify({"error": "db error", "detail": str(e)}), 500

    if request.method == "GET":
        print("List models (groups={})".format(groups))
        return getModelsDb(groups=groups)

    return jsonify({"error": "unsupported method"}), 405
