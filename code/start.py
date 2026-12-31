#
#
#
# File to start
#
# Lissen for events from the que
#!/usr/bin/env python
import json
import os
import queue
import re
import time

from flask import Flask, Response, request, render_template, url_for, redirect, jsonify, stream_with_context
from flask_cors import CORS
from flask_swagger_ui import get_swaggerui_blueprint
from prometheus_flask_exporter import PrometheusMetrics
from maps import maps, mapsSearch, mapsSearchV2, mapsSeriesV2
from models import models
from event import event, recent, authorize_mission_read
from missions import missions, mission, missionValidate, missionHello
from pictures import upload_picture, download_picture
from openapi import OPENAPI_SPEC
from sse_bridge import start_bridge, subscribe
from db.postgis import (getRecentEvents, healthcheck as pg_healthcheck, releaseConnection,
                        listMissionsScoped, getMissionScoped, getEventsRange,
                        listPictureEvents, getMapScoped)
import mission_read
from auth import verify_map_request, verify_model_request
from jwt_auth import get_auth_context, JwtError
from search_auth import resolve_search_auth

app = Flask(__name__)


# db.postgis functions borrow a pooled connection and hand it straight back, but
# a handler that reaches for `conn` itself borrows outside that. Release at the
# end of the request so such a handler cannot pin a connection for the life of
# the thread (or, on the SSE routes, the life of the stream). No handler does
# today — /readyz was the one and now uses its own connection — so this is a
# backstop for the next one rather than something the current routes rely on.
@app.teardown_appcontext
def _release_pg_connection(exc):
	releaseConnection()

# Cap picture (and any) upload bodies so a runaway request can't exhaust memory.
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_BYTES", 25 * 1024 * 1024))
# The dashboard opens the SSE stream with EventSource {withCredentials: true},
# so responses must carry Access-Control-Allow-Credentials: true — which in turn
# forbids a wildcard Access-Control-Allow-Origin. Allowlist specific origins
# (override via CORS_ORIGINS, comma-separated) and enable credentials.
_default_cors = (
    "https://dash.ollebo.com,https://ollebo.com,https://www.ollebo.com,"
    "https://maps.ollebo.com"
)
_cors_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", _default_cors).split(",") if o.strip()]
# Local dev hits this API straight from a dev server whose origin keeps moving:
# vite picks 3000/5173 (and 4173 for `preview`), a taken port bumps it again, and
# http://localhost:X and http://127.0.0.1:X are *different* origins to the
# browser. Match any loopback port instead of chasing them one at a time; set
# CORS_ALLOW_LOOPBACK=0 to drop them (e.g. a deployment that only serves the
# ollebo.com hosts above).
if os.environ.get("CORS_ALLOW_LOOPBACK", "1") != "0":
    _cors_origins.append(re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", re.IGNORECASE))
CORS(app, resources={r"/*": {"origins": _cors_origins}}, supports_credentials=True)
def _metrics_path_label(req):
    # Label requests by route template (/maps/<mapid>), never the raw path:
    # raw paths put every id in a label (~300k series). Unmatched requests
    # (404s, scanners) share one label.
    return req.url_rule.rule if req.url_rule else "<unmatched>"


# prometheus_flask_exporter names the label after the callable; keep it "path".
_metrics_path_label.__name__ = "path"


metrics = PrometheusMetrics(app, path="/metrics", group_by=_metrics_path_label)


@app.before_request
def _hide_metrics_from_ingress():
    # Prometheus scrapes the pod IP directly; anything that came through
    # Traefik carries X-Forwarded-For. Keep /metrics off api.ollebo.com.
    if request.path == "/metrics" and request.headers.get("X-Forwarded-For"):
        return jsonify({"error": "not found"}), 404

start_bridge()


if not os.environ.get("API_KEY"):
    print("WARN: API_KEY admin override env var not set")


SWAGGER_URL = "/doc"
API_SPEC_URL = "/doc/openapi.json"
swaggerui_blueprint = get_swaggerui_blueprint(
    SWAGGER_URL,
    API_SPEC_URL,
    config={"app_name": "Ollebo API"},
)
app.register_blueprint(swaggerui_blueprint, url_prefix=SWAGGER_URL)


@app.route(API_SPEC_URL, methods=["GET"])
def openapiSpec():
    return jsonify(OPENAPI_SPEC)


def _log_jwt_failure(route, reason):
	fwd = request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-Ip") or "?"
	print("ERROR {} unauthorized: reason={} ip={}".format(route, reason, fwd))


@app.route("/maps/",methods = ['GET', 'POST', 'PUT'])
def mapsRoute():
	payload = request.get_json(silent=True)
	if request.method in ('PUT', 'POST'):
		unauthorized = verify_map_request(request.method, payload, request.headers.get)
		if unauthorized is not None:
			body, status = unauthorized
			return jsonify(body), status
		return maps(payload, request)
	try:
		groups = get_auth_context(request.headers.get)
	except JwtError as e:
		_log_jwt_failure("GET /maps/", str(e))
		return jsonify({"error": "unauthorized", "detail": str(e)}), 401
	return maps(payload, request, groups=groups)

@app.route("/maps/<mapid>",methods = ['PATCH'])
def mapPatchRoute(mapid):
	# The map-maker worker reports results via PATCH /maps/<mapid> with the full
	# record in the body. The UUID in the URL is authoritative for the row being
	# updated; cross-check it against body.mapid/mapID so a mismatched body can't
	# update the wrong map. Update logic is shared with POST (see maps()).
	payload = request.get_json(silent=True)
	if isinstance(payload, dict):
		body_mapid = payload.get("mapid") or payload.get("mapID")
		if body_mapid and str(body_mapid) != str(mapid):
			print("ERROR PATCH /maps/ mapid mismatch: url={} body={}".format(mapid, body_mapid))
			return jsonify({"error": "mapid mismatch", "url": mapid, "body": body_mapid}), 400
		payload["mapid"] = mapid
	unauthorized = verify_map_request(request.method, payload, request.headers.get)
	if unauthorized is not None:
		body, status = unauthorized
		return jsonify(body), status
	return maps(payload, request)

@app.route("/models/",methods = ['GET', 'POST', 'PUT'])
def modelsRoute():
	payload = request.get_json(silent=True)
	if request.method in ('PUT', 'POST'):
		unauthorized = verify_model_request(request.method, payload, request.headers.get)
		if unauthorized is not None:
			body, status = unauthorized
			return jsonify(body), status
		return models(payload, request)
	try:
		groups = get_auth_context(request.headers.get)
	except JwtError as e:
		_log_jwt_failure("GET /models/", str(e))
		return jsonify({"error": "unauthorized", "detail": str(e)}), 401
	return models(payload, request, groups=groups)

def _space_event_stream(label, subject_format, event, shape):
	# Server-sent events for the caller's own spaces. Members only: one
	# subscription per space the caller belongs to (subject_format takes the
	# space id), so another space's events never reach this connection.
	# Optional ?space=<id> narrows it to one of those spaces; it can never
	# widen it.
	try:
		groups, _via = resolve_search_auth(request.headers.get, cookies_get=request.cookies.get)
	except JwtError as e:
		_log_jwt_failure(label, str(e))
		return jsonify({"error": "unauthorized", "detail": str(e)}), 401
	if not groups:
		return jsonify({"error": "unauthorized"}), 401
	spaces = sorted({str(g).lower() for g in groups})
	wanted = (request.args.get("space") or "").strip().lower()
	if wanted:
		if wanted not in spaces:
			return jsonify({"error": "forbidden"}), 403
		spaces = [wanted]

	subs = [subscribe(subject_format.format(s), shape=shape) for s in spaces]

	def gen():
		try:
			yield "event: ready\ndata: {}\n\n"
			idle = 0.0
			while True:
				sent = False
				for q, _cancel in subs:
					try:
						item = q.get_nowait()
					except queue.Empty:
						continue
					sent = True
					yield "event: " + event + "\ndata: " + json.dumps(item, default=str) + "\n\n"
				if sent:
					idle = 0.0
					continue
				time.sleep(0.5)
				idle += 0.5
				if idle >= 15:
					idle = 0.0
					yield ": ping\n\n"
		finally:
			for _q, cancel in subs:
				cancel()

	return Response(
		stream_with_context(gen()),
		mimetype="text/event-stream",
		headers={
			"Cache-Control": "no-cache",
			"X-Accel-Buffering": "no",
			"Connection": "keep-alive",
		},
	)

@app.route("/models/stream", methods=['GET'])
def modelsStreamRoute():
	# Live status of the caller's own models (pending -> processing -> ready or
	# failed) while a worker converts them.
	return _space_event_stream(
		"GET /models/stream", "models.status.{}.>", "model",
		lambda wrapper: {"timestamp": wrapper.get("timestamp"), "model": wrapper.get("data")})

@app.route("/annotations/stream", methods=['GET'])
def annotationsStreamRoute():
	# Tells open browsers that a measurement or note in their space was added,
	# changed or removed, so they can fetch the list again from dw. The event
	# carries only the id and what happened, never the annotation itself: dw
	# stays the only place that hands out annotation data.
	def shape(wrapper):
		data = wrapper.get("data") or {}
		return {"timestamp": wrapper.get("timestamp"),
			"annotation": {"id": data.get("id"), "action": data.get("action")}}
	return _space_event_stream(
		"GET /annotations/stream", "annotations.changed.{}", "annotation", shape)

@app.route("/models/<modelid>",methods = ['PATCH'])
def modelPatchRoute(modelid):
	# The map-maker worker copies the model file into the public/private bucket
	# and reports the new path via PATCH /models/<modelid>. Mirror the maps flow:
	# the URL UUID is authoritative; cross-check it against body.modelid/modelID.
	payload = request.get_json(silent=True)
	if isinstance(payload, dict):
		body_modelid = payload.get("modelid") or payload.get("modelID")
		if body_modelid and str(body_modelid) != str(modelid):
			print("ERROR PATCH /models/ modelid mismatch: url={} body={}".format(modelid, body_modelid))
			return jsonify({"error": "modelid mismatch", "url": modelid, "body": body_modelid}), 400
		payload["modelid"] = modelid
	unauthorized = verify_model_request(request.method, payload, request.headers.get)
	if unauthorized is not None:
		body, status = unauthorized
		return jsonify(body), status
	return models(payload, request)

@app.route("/search/",methods = ['POST'])
def searchRoute():
	payload = request.get_json(silent=True)
	try:
		groups = get_auth_context(request.headers.get)
	except JwtError as e:
		_log_jwt_failure("POST /search/", str(e))
		return jsonify({"error": "unauthorized", "detail": str(e)}), 401
	return mapsSearch(payload, groups=groups)


def _search_v2(route, handler):
	payload = request.get_json(silent=True)
	try:
		groups, _via = resolve_search_auth(request.headers.get, cookies_get=request.cookies.get)
	except JwtError as e:
		_log_jwt_failure(route, str(e))
		return jsonify({"error": "unauthorized", "detail": str(e)}), 401
	body, status = handler(payload, groups=groups)
	return jsonify(body), status


@app.route("/search/v2",methods = ['POST'])
def searchV2Route():
	return _search_v2("POST /search/v2", mapsSearchV2)


@app.route("/search/v2/series",methods = ['POST'])
def searchSeriesV2Route():
	return _search_v2("POST /search/v2/series", mapsSeriesV2)


@app.route("/missions/",methods = ['GET', 'POST', 'PUT'])
def missionsRoute():
	payload = request.get_json(silent=True)
	return missions(payload,request)

@app.route("/mission/<id>",methods = ['GET', 'POST', 'PUT'])
def missionRoute(id):
	payload = request.get_json(silent=True)
	return mission(id,request)

# ---- Space-scoped reads (/v2). Bearer JWT optional: without one only public
# missions/maps are visible; with one, the caller's `groups` spaces are added.
# The legacy unscoped /missions/ and /mission/<id> above are left for existing
# callers; new clients (MCP, dashboards) must use these.

def _scoped_groups(route):
	"""(groups, None) or (None, error_response)."""
	try:
		return get_auth_context(request.headers.get), None
	except JwtError as e:
		_log_jwt_failure(route, str(e))
		return None, (jsonify({"error": "unauthorized", "detail": str(e)}), 401)


def _readable_mission(mission_id, route, members_only=False):
	"""Resolve a mission the caller may read.

	members_only=True is for material that is never public (raw pictures):
	a public mission is not enough, the caller must belong to its space.
	Returns (mission_row, None) or (None, error_response).
	"""
	mid = mission_read.parse_uuid(mission_id)
	if mid is None:
		return None, (jsonify({"error": "not found"}), 404)
	groups, err = _scoped_groups(route)
	if err:
		return None, err
	mission_row = getMissionScoped(mid, groups)
	if mission_row is None:
		# Same answer for "does not exist" and "not yours": no probing.
		return None, (jsonify({"error": "not found"}), 404)
	if members_only and not mission_read.is_member(groups, mission_row.get("space_id")):
		if not groups:
			return None, (jsonify({"error": "unauthorized"}), 401)
		return None, (jsonify({"error": "not found"}), 404)
	return mission_row, None


def _bad_request(e):
	return jsonify({"error": "bad_request", "detail": str(e)}), 400


@app.route("/v2/missions", methods=['GET'])
def missionsScopedRoute():
	groups, err = _scoped_groups("GET /v2/missions")
	if err:
		return err
	try:
		q = mission_read.parse_list_query(request.args)
	except mission_read.BadRequest as e:
		return _bad_request(e)
	rows = listMissionsScoped(groups, q["limit"], q["offset"])
	if rows is None:
		return jsonify({"error": "query_failed"}), 500
	return jsonify(mission_read.page(rows, q["limit"], q["offset"]))


@app.route("/v2/missions/<mission_id>", methods=['GET'])
def missionScopedRoute(mission_id):
	row, err = _readable_mission(mission_id, "GET /v2/missions/<id>")
	if err:
		return err
	return jsonify(row)


@app.route("/v2/missions/<mission_id>/events", methods=['GET'])
def missionEventsRangeRoute(mission_id):
	row, err = _readable_mission(mission_id, "GET /v2/missions/<id>/events")
	if err:
		return err
	try:
		q = mission_read.parse_events_query(request.args)
	except mission_read.BadRequest as e:
		return _bad_request(e)
	rows = getEventsRange(row["id"], q["from"], q["to"], q["type"], q["limit"], q["offset"])
	if rows is None:
		return jsonify({"error": "query_failed"}), 500
	body = mission_read.page(rows, q["limit"], q["offset"])
	body["from"], body["to"] = q["from"].isoformat(), q["to"].isoformat()
	return jsonify(body)


@app.route("/v2/missions/<mission_id>/pictures", methods=['GET'])
def missionPicturesRoute(mission_id):
	# Raw drone photos are never spread outside the owning space, even for a
	# public mission (spridningstillstand.md section 3), so members only.
	row, err = _readable_mission(mission_id, "GET /v2/missions/<id>/pictures", members_only=True)
	if err:
		return err
	try:
		q = mission_read.parse_list_query(request.args)
	except mission_read.BadRequest as e:
		return _bad_request(e)
	rows = listPictureEvents(row["id"], q["limit"], q["offset"])
	if rows is None:
		return jsonify({"error": "query_failed"}), 500
	body = mission_read.page(rows, q["limit"], q["offset"])
	for item in body["items"]:
		item["download"] = "/mission/{}/picture/{}".format(row["id"], item["picture_id"])
	return jsonify(body)


@app.route("/v2/maps/<mapid>", methods=['GET'])
def mapScopedRoute(mapid):
	mid = mission_read.parse_uuid(mapid)
	if mid is None:
		return jsonify({"error": "not found"}), 404
	groups, err = _scoped_groups("GET /v2/maps/<id>")
	if err:
		return err
	row = getMapScoped(mid, groups)
	if row is None:
		return jsonify({"error": "not found"}), 404
	return jsonify(row)


@app.route("/mission/validate/<key>",methods = ['GET'])
def missionValidateRoute(key):
	return missionValidate(key, request)

@app.route("/mission/<key>/hello",methods = ['GET', 'POST'])
def missionHelloRoute(key):
	return missionHello(key, request)

@app.route("/mission/<key>/picture/<picture_id>",methods = ['GET', 'PUT'])
def missionPictureRoute(key, picture_id):
	# PUT = phase 2 of the picture flow: raw image bytes uploaded (possibly much)
	# later than the phase-1 picture event. GET = retrieve those bytes back.
	if request.method == 'PUT':
		return upload_picture(key, picture_id, request)
	return download_picture(key, picture_id, request)



@app.route("/event/<mission_id>",methods = ['PUT'])
def eventsRoute(mission_id):
	payload = request.get_json(silent=True)
	return event(payload,request,mission_id)


@app.route("/event/<mission_id>/recent", methods=['GET'])
def eventRecentRoute(mission_id):
	mission, _subject, denied = authorize_mission_read(mission_id, request.headers.get)
	if denied is not None:
		body, status = denied
		if status in (401, 403):
			_log_jwt_failure("GET /event/{}/recent".format(mission_id), body.get("detail", body.get("error")))
		return jsonify(body), status
	try:
		minutes = int(request.args.get("minutes", 15))
	except (TypeError, ValueError):
		minutes = 15
	return recent(mission["id"], minutes)


@app.route("/event/public/stream", methods=['GET'])
def eventPublicStreamRoute():
	# Firehose of ALL public missions (NATS subject events.public.>). No auth —
	# public by definition. Live-only (no cross-mission backfill); each `live`
	# frame carries mission_id so consumers know which mission it came from.
	# Static path is ranked above the dynamic /event/<mission_id>/stream rule.
	q, cancel = subscribe("events.public.>")

	def gen():
		try:
			yield "event: ready\ndata: {}\n\n"
			while True:
				try:
					item = q.get(timeout=15)
					yield "event: live\ndata: " + json.dumps(item, default=str) + "\n\n"
				except queue.Empty:
					yield ": ping\n\n"
		finally:
			cancel()

	return Response(
		stream_with_context(gen()),
		mimetype="text/event-stream",
		headers={
			"Cache-Control": "no-cache",
			"X-Accel-Buffering": "no",
			"Connection": "keep-alive",
		},
	)


@app.route("/event/<mission_id>/stream", methods=['GET'])
def eventStreamRoute(mission_id):
	mission, subject, denied = authorize_mission_read(mission_id, request.headers.get)
	if denied is not None:
		body, status = denied
		if status in (401, 403):
			_log_jwt_failure("GET /event/{}/stream".format(mission_id), body.get("detail", body.get("error")))
		return jsonify(body), status

	canonical_id = mission["id"]
	q, cancel = subscribe(subject)

	def gen():
		try:
			for row in getRecentEvents(canonical_id, 15):
				yield "event: backfill\ndata: " + json.dumps(row, default=str) + "\n\n"
			yield "event: ready\ndata: {}\n\n"
			while True:
				try:
					item = q.get(timeout=15)
					yield "event: live\ndata: " + json.dumps(item, default=str) + "\n\n"
				except queue.Empty:
					yield ": ping\n\n"
		finally:
			cancel()

	return Response(
		stream_with_context(gen()),
		mimetype="text/event-stream",
		headers={
			"Cache-Control": "no-cache",
			"X-Accel-Buffering": "no",
			"Connection": "keep-alive",
		},
	)



@app.route("/version", methods=["GET"])
@metrics.do_not_track()
def version():
	# APP_VERSION is baked into the image at build time from the commit SHA
	# (see Dockerfile / CI). "dev" for local/unstamped builds.
	return jsonify({"name": "ollebo-api", "version": os.environ.get("APP_VERSION", "dev")}), 200


@app.route("/healthz", methods=["GET"])
@metrics.do_not_track()
def healthz():
	return "ok", 200


@app.route("/readyz", methods=["GET"])
@metrics.do_not_track()
def readyz():
	# Runs on db.postgis's dedicated probe connection, not the request pool: a
	# saturated pod is busy, not broken, and must stay in the Service. Only an
	# unreachable Postgres fails this.
	try:
		pg_healthcheck()
		return "ok", 200
	except Exception as e:
		return "not ready: {}".format(e), 503


@app.route("/", methods = ['GET', 'POST'])
def start():
	if request.method == 'POST':
		print(request.get_data(as_text=True))
		return "Move along nothing to see"
	else:
		return "Get along nothing to see"
