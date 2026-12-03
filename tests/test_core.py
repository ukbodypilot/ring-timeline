"""ring-timeline tests: stdlib only, no Ring account, no network.

    python -I tests/test_core.py
"""
import base64
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ring_timeline as rt  # noqa: E402

SAMPLE = {  # shape of one Ring location-history item (made-up values)
    "event_id": "900001", "event_type": "motion", "recording_status": "ready",
    "start_time": "2026-01-01T10:00:00.000Z", "end_time": "2026-01-01T10:00:30.000Z", "duration_ms": 30000,
    "device": {"id": 42, "description": "Porch", "type": "stickup_cam"},
    "cv": {"person_detected": True},
    "visualizations": {"cloud_media_visualization": {"media": [
        {"file_type": "VIDEO", "url": "https://cdn.example/v.mp4", "start_time": "2026-01-01T10:00:00.000Z",
         "end_time": "2026-01-01T10:00:30.500Z", "custom_metadata": {"ding_id": "777"}},
        {"file_type": "THUMBNAIL", "url": "https://cdn.example/t"},
    ]}},
}


class ParseTests(unittest.TestCase):
    def test_parse_event(self):
        e = rt.parse_event(SAMPLE, 123)
        self.assertEqual(e["id"], "900001")
        self.assertEqual(e["ding"], "777")
        self.assertEqual(e["cam"], 42)
        self.assertEqual(e["end"] - e["start"], 30500)          # media times win over event times
        self.assertTrue(e["person"] and e["ready"])
        self.assertEqual(e["url"], "https://cdn.example/v.mp4")
        self.assertEqual(e["url_at"], 123)
        self.assertEqual(e["thumb_url"], "https://cdn.example/t")

    def test_in_progress_event_uses_event_id(self):
        it = dict(SAMPLE, recording_status="pending", visualizations={})
        e = rt.parse_event(it, 1)
        self.assertEqual(e["ding"], "900001")
        self.assertIsNone(e["url"])
        self.assertFalse(e["ready"])

    def test_public_hides_thumb_url(self):
        p = rt.public(rt.parse_event(SAMPLE, 1))
        self.assertNotIn("thumb_url", p)
        self.assertTrue(p["thumb"])

    def test_is_loopback(self):
        for h in ("127.0.0.1", "::1", "localhost"):
            self.assertTrue(rt.is_loopback(h), h)
        for h in ("0.0.0.0", "", "192.168.1.5", "example.com"):
            self.assertFalse(rt.is_loopback(h), h)


class FakeDemo(rt.Demo):
    """Demo without ffmpeg: tiny placeholder files."""

    def _make_clips(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        for cid, *_ in self.CAMS:
            (self.cache / f"{cid}.mp4").write_bytes(bytes(range(256)) * 4)    # 1024 bytes
            (self.cache / f"{cid}.jpg").write_bytes(b"\xff\xd8jpeg")
        self.ready.set()


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = FakeDemo(self.tmp.name)
        self.d.ready.wait(5)                       # the clip thread must finish before cleanup

    def tearDown(self):
        self.tmp.cleanup()

    def test_events_stable_and_in_window(self):
        end = int(time.time() * 1000) - 60_000
        start = end - 3600_000
        a, _ = self.d.events(start, end)
        b, _ = self.d.events(start, end)
        strip = lambda evs: [{k: v for k, v in e.items() if k != "url_at"} for e in evs]   # url_at = now
        self.assertEqual(strip(a), strip(b))
        self.assertTrue(a)
        for e in a:
            self.assertLessEqual(e["start"], end)
            self.assertGreaterEqual(e["end"], start)
            self.assertTrue(e["id"].isdigit())
        self.assertEqual([e["start"] for e in a], sorted(e["start"] for e in a))

    def test_walk_moves_camera_to_camera(self):
        end = int(time.time() * 1000)
        evs, _ = self.d.events(end - 3 * 3600_000, end)
        person = [e for e in evs if e["person"] and e["cam"] == 101]
        self.assertTrue(person)
        s = person[0]["start"]
        hall = [e for e in evs if e["cam"] == 102 and 0 < e["start"] - s <= 30_000]
        self.assertTrue(hall, "a Hall clip follows the Front Door clip")


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        rt.SRC = FakeDemo(cls.tmp.name)
        rt.SRC.ready.wait(5)
        rt.CFG = {"apps": [], "password": ""}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), rt.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_page_and_status(self):
        self.assertEqual(self.get("/")[0], 200)
        code, _, body = self.get("/api/status")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["demo"])

    def test_events_window_validation(self):
        self.assertEqual(self.get("/api/events")[0], 400)
        self.assertEqual(self.get("/api/events?start=10&end=5")[0], 400)
        self.assertEqual(self.get(f"/api/events?start=0&end={25 * 3600_000}")[0], 400)
        now = int(time.time() * 1000)
        code, _, body = self.get(f"/api/events?start={now - 3600_000}&end={now}")
        self.assertEqual(code, 200)
        j = json.loads(body)
        self.assertTrue(all("thumb_url" not in e for e in j["events"]))

    def test_range_requests(self):
        code, h, body = self.get("/demo/101.mp4", {"Range": "bytes=100-199"})
        self.assertEqual(code, 206)
        self.assertEqual(h["Content-Range"], "bytes 100-199/1024")
        self.assertEqual(body, bytes(range(100, 200)))
        code, h, body = self.get("/demo/101.mp4", {"Range": "bytes=-24"})
        self.assertEqual((code, len(body)), (206, 24))
        code, h, _ = self.get("/demo/101.mp4", {"Range": "bytes=5000-"})
        self.assertEqual(code, 416)
        code, h, body = self.get("/demo/101.mp4")
        self.assertEqual((code, len(body), h.get("Accept-Ranges")), (200, 1024, "bytes"))

    def test_no_path_traversal(self):
        for p in ("/static/../ring_timeline.py", "/static/%2e%2e/ring_timeline.py", "/demo/../../etc/passwd"):
            self.assertEqual(self.get(p)[0], 404, p)

    def test_thumb(self):
        now = int(time.time() * 1000)
        ev = json.loads(self.get(f"/api/events?start={now - 3600_000}&end={now}")[2])["events"][0]
        code, h, body = self.get(f"/api/thumb?id={ev['id']}")
        self.assertEqual((code, h["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(self.get("/api/thumb?id=abc")[0], 400)

    def test_password(self):
        rt.CFG["password"] = "s3cret"
        rt.GATE.fails.clear()
        try:
            code, h, _ = self.get("/api/status")
            self.assertEqual(code, 401)
            self.assertIn("Basic", h["WWW-Authenticate"])
            good = "Basic " + base64.b64encode(b"anyone:s3cret").decode()
            bad = "Basic " + base64.b64encode(b"anyone:nope").decode()
            self.assertEqual(self.get("/api/status", {"Authorization": good})[0], 200)
            for _ in range(rt.AUTH_FAIL_LIMIT):
                self.assertEqual(self.get("/api/status", {"Authorization": bad})[0], 401)
            self.assertEqual(self.get("/api/status", {"Authorization": good})[0], 429)    # locked out for a while
        finally:
            rt.CFG["password"] = ""
            rt.GATE.fails.clear()


class StartupTests(unittest.TestCase):
    def test_refuses_open_bind_without_password(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(rt.main(["--data", d, "--bind", "0.0.0.0", "--port", "0"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
