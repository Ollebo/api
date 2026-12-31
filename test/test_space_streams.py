"""The space-scoped event streams (/models/stream, /annotations/stream).

Run from the repository root, with the api's requirements installed:

    python3 test/test_space_streams.py

NATS, the database and the login are replaced: the test checks who may subscribe to what,
and what an event carries.
"""
import json
import os
import queue
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "code"))

subscribed = []


def fake_subscribe(subject, shape=None):
    q = queue.Queue()
    subscribed.append((subject, shape, q))
    return q, lambda: None


bridge = types.ModuleType("sse_bridge")
bridge.start_bridge = lambda: None
bridge.subscribe = fake_subscribe
sys.modules["sse_bridge"] = bridge

# The database module connects when it is imported. Nothing here touches the
# database, so every name it offers becomes a function that does nothing.
database = types.ModuleType("db.postgis")
database.__all__ = []  # for `from db.postgis import *`
database.__getattr__ = lambda name: (lambda *args, **kwargs: None)
import db  # noqa: E402  (the real package; only its postgis module is replaced)

db.postgis = database
sys.modules["db.postgis"] = database

import start  # noqa: E402

SPACE_A = "11111111-1111-1111-1111-111111111111"
SPACE_B = "22222222-2222-2222-2222-222222222222"
OTHER = "99999999-9999-9999-9999-999999999999"


class StreamTest(unittest.TestCase):
    def setUp(self):
        subscribed.clear()
        self.client = start.app.test_client()
        self._auth = start.resolve_search_auth

    def tearDown(self):
        start.resolve_search_auth = self._auth

    def login(self, groups):
        start.resolve_search_auth = lambda *a, **k: (groups, "test")

    def first_events(self, path, feed, count):
        """Open the stream, feed the queues once subscribed, read `count` events."""
        response = self.client.get(path, buffered=False)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype == "text/event-stream")
        chunks = response.response
        events = [next(chunks).decode()]  # "ready": the subscriptions exist now
        feed()
        while len(events) < count:
            events.append(next(chunks).decode())
        response.close()
        return events

    def test_anonymous_is_refused(self):
        self.login(None)
        for path in ("/annotations/stream", "/models/stream"):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(subscribed, [])

    def test_bad_token_is_refused(self):
        def fail(*a, **k):
            raise start.JwtError("bad token")
        start.resolve_search_auth = fail
        self.assertEqual(self.client.get("/annotations/stream").status_code, 401)
        self.assertEqual(subscribed, [])

    def test_another_space_cannot_be_asked_for(self):
        self.login([SPACE_A])
        self.assertEqual(self.client.get("/annotations/stream?space=" + OTHER).status_code, 403)
        self.assertEqual(subscribed, [])

    def test_subscribes_only_to_the_callers_spaces(self):
        self.login([SPACE_B, SPACE_A.upper()])
        self.first_events("/annotations/stream", lambda: None, 1)
        self.assertEqual([s[0] for s in subscribed],
                         ["annotations.changed." + SPACE_A, "annotations.changed." + SPACE_B])

    def test_space_parameter_narrows(self):
        self.login([SPACE_A, SPACE_B])
        self.first_events("/annotations/stream?space=" + SPACE_B, lambda: None, 1)
        self.assertEqual([s[0] for s in subscribed], ["annotations.changed." + SPACE_B])

    def test_event_carries_only_id_and_action(self):
        self.login([SPACE_A])

        def feed():
            _subject, shape, q = subscribed[0]
            q.put(shape({"timestamp": "t1", "data": {
                "id": "a1", "action": "created", "text": "secret note", "geometry": {"type": "Point"}}}))
        events = self.first_events("/annotations/stream", feed, 2)
        self.assertEqual(events[0], "event: ready\ndata: {}\n\n")
        self.assertTrue(events[1].startswith("event: annotation\ndata: "))
        body = json.loads(events[1].split("data: ", 1)[1])
        self.assertEqual(body, {"timestamp": "t1", "annotation": {"id": "a1", "action": "created"}})

    def test_models_stream_is_unchanged(self):
        self.login([SPACE_A])

        def feed():
            _subject, shape, q = subscribed[0]
            q.put(shape({"timestamp": "t2", "data": {"modelid": "m1", "status": "ready"}}))
        events = self.first_events("/models/stream", feed, 2)
        self.assertEqual(subscribed[0][0], "models.status." + SPACE_A + ".>")
        self.assertTrue(events[1].startswith("event: model\ndata: "))
        body = json.loads(events[1].split("data: ", 1)[1])
        self.assertEqual(body, {"timestamp": "t2", "model": {"modelid": "m1", "status": "ready"}})


if __name__ == "__main__":
    unittest.main()
