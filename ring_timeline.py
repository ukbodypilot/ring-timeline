#!/usr/bin/env python3
"""Ring multi-camera timeline: one page, every camera on a shared scrub timeline.

Nothing is recorded or cached on disk. The page asks this service for a time window; the service makes
one paged call to Ring's location-wide event history (/evm/v2/history/locations/<id>), which returns every
camera's clips with start/end times AND a signed MP4 URL on Ring's CDN. The browser plays those URLs
directly (no auth, Range/206, ~15 min expiry), so video never passes through this box.

    python -I ring_timeline.py                 # needs data/token.json from auth.py
    python -I ring_timeline.py --demo          # made-up cameras and clips, no Ring account needed
    python -I ring_timeline.py --data DIR      # config.json / token.json somewhere else

Listens on 127.0.0.1 by default. It refuses any other address unless a password is set (HTTP Basic).
"""
import argparse
import asyncio
import base64
import hmac
import ipaddress
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

VERSION = "1.0.0"
HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
DEFAULT_UA = "ring-timeline/1.0"

LOC_HIST = "/evm/v2/history/locations/{0}"
PLAY_URL = "/clients_api/dings/{0}/share/play"
MAX_SPAN_MS = 24 * 3600 * 1000 + 60_000
MAX_PAGES = 30                  # x200 events: a very busy day is ~2000
RING_TIMEOUT = 25               # per Ring call (s)
CALL_TIMEOUT = 120              # whole request incl. paging (s); the HTTP thread gives up after this
DEVICE_TTL = 600                # re-read the camera list every 10 min
CLIP_TTL = 600                  # Ring's signed URLs last 900 s
THUMB_CACHE_MAX = 600           # decoded JPEG thumbnails kept in memory (~15-30 KB each)
THUMB_TIMEOUT = 10              # download + decode (s)
AUTH_FAIL_LIMIT = 8             # failed logins per client address ...
AUTH_FAIL_WINDOW = 300          # ... per 5 minutes before it is refused outright

log = logging.getLogger("ring-timeline")

CTYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
          ".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
          ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json",
          ".mp4": "video/mp4", ".jpg": "image/jpeg"}


class Paths:
    def __init__(self, data):
        self.data = Path(data).expanduser().resolve()
        self.token = self.data / "token.json"
        self.hwid = self.data / "hardware_id"
        self.config = self.data / "config.json"


P = Paths(HERE / "data")


def load_config():
    cfg = {"port": 9878, "bind": "127.0.0.1", "apps": [], "user_agent": DEFAULT_UA,
           "username": "", "password": ""}
    try:
        cfg.update(json.loads(P.config.read_text()))
    except FileNotFoundError:
        pass
    except Exception as e:      # a broken config must not stop the service
        log.warning("config.json unreadable: %s", e)
    return cfg


def is_loopback(host):
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def iso_ms(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def ms_iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Stats:
    """Counters for /api/status (instrumented from the first commit)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.c = {"ring_calls": 0, "ring_errors": 0, "window_requests": 0, "window_cache_hits": 0,
                  "events_served": 0, "clip_resolves": 0, "clip_cache_hits": 0, "token_refreshes": 0,
                  "http_timeouts": 0, "thumbs_decoded": 0, "thumb_cache_hits": 0, "thumb_errors": 0,
                  "thumb_url_refreshes": 0, "auth_failures": 0}
        self.last_ok = None
        self.last_error = None
        self.last_error_at = None
        self.started = time.time()

    def bump(self, k, n=1):
        with self.lock:
            self.c[k] = self.c.get(k, 0) + n

    def ok(self):
        with self.lock:
            self.last_ok = time.time()

    def err(self, msg):
        with self.lock:
            self.c["ring_errors"] += 1
            self.last_error, self.last_error_at = str(msg)[:300], time.time()

    def snapshot(self):
        with self.lock:
            return {"counters": dict(self.c), "last_ok": self.last_ok, "last_error": self.last_error,
                    "last_error_at": self.last_error_at, "uptime_s": int(time.time() - self.started)}


STATS = Stats()


class LoginRejected(Exception):
    """Ring refused the saved login (expired or revoked token)."""


def save_token(tok):
    tmp = P.token.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok))
    os.chmod(tmp, 0o600)
    os.replace(tmp, P.token)
    STATS.bump("token_refreshes")
    log.info("token refreshed and saved")


def parse_event(it, now_ms):
    """One item of Ring's location history -> the event dict the page uses (plus thumb_url, kept server side)."""
    media = ((it.get("visualizations") or {}).get("cloud_media_visualization") or {}).get("media") or []
    vid = next((m for m in media if m.get("file_type") == "VIDEO"), None) or {}
    th = next((m for m in media if m.get("file_type") == "THUMBNAIL" and m.get("url")), None)
    start = vid.get("start_time") or it.get("start_time")
    end = vid.get("end_time") or it.get("end_time")
    if not start:
        return None
    s = iso_ms(start)
    e = iso_ms(end) if end else s + int(it.get("duration_ms") or 0)
    meta = vid.get("custom_metadata") or {}
    return {
        "id": str(it.get("event_id")),
        # in-progress events have no media yet; their event id is the ding id
        "ding": str(meta.get("ding_id") or it.get("event_id") or "") or None,
        "cam": (it.get("device") or {}).get("id"),
        "start": s, "end": max(e, s + 1000),
        "kind": it.get("event_type"),
        "person": bool((it.get("cv") or {}).get("person_detected")),
        "ready": it.get("recording_status") == "ready",
        "url": vid.get("url"),
        "url_at": now_ms if vid.get("url") else None,
        "thumb_url": th["url"] if th else None,     # stripped before it goes to the browser
    }


def public(ev):
    return {k: v for k, v in ev.items() if k != "thumb_url"} | {"thumb": bool(ev.get("thumb_url"))}


class RingClient:
    """Owns the one Ring login, on its own asyncio loop thread. HTTP threads call run()."""

    demo = False

    def __init__(self, user_agent):
        self.ua = user_agent
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="ring-loop", daemon=True).start()
        self.auth = None
        self.ring = None
        self.cams = []
        self.location = None
        self.devices_at = 0
        self.login_needed = False
        self.sem = None
        self.windows = {}       # (start, end) -> (fetched_at, events)
        self.clips = {}         # ding -> (url, fetched_at)
        self.thumbs = {}        # event id -> (thumb url, fetched_at, start, end)

    def run(self, coro_fn, *args):
        fut = asyncio.run_coroutine_threadsafe(coro_fn(*args), self.loop)
        try:
            return fut.result(CALL_TIMEOUT)
        except TimeoutError:
            fut.cancel()
            STATS.bump("http_timeouts")
            raise

    async def _guard(self, aw, timeout):
        from ring_doorbell import AuthenticationError
        STATS.bump("ring_calls")
        try:
            r = await asyncio.wait_for(aw, timeout)
        except AuthenticationError as e:
            self.login_needed = True
            STATS.err(f"login rejected: {e}")
            raise LoginRejected(str(e)) from e
        except Exception as e:
            STATS.err(repr(e))
            raise
        STATS.ok()
        return r

    async def _query(self, url, params):
        async with self.sem:
            r = await self._guard(self.ring.async_query(url, extra_params=params), RING_TIMEOUT)
        return r.json()

    async def _ensure(self):
        if self.sem is None:
            self.sem = asyncio.Semaphore(2)
        if self.ring is None:
            from ring_doorbell import Auth, Ring
            if not P.token.exists() or not P.hwid.exists():
                self.login_needed = True
                raise LoginRejected("no Ring login yet: run auth.py")
            self.auth = Auth(self.ua, json.loads(P.token.read_text()), save_token,
                             hardware_id=P.hwid.read_text().strip())
            self.ring = Ring(self.auth)
        if time.time() - self.devices_at > DEVICE_TTL or not self.cams:
            await self._guard(self.ring.async_update_data(), RING_TIMEOUT * 2)
            vids = list(self.ring.devices().video_devices)
            self.cams = sorted(({"id": d.device_api_id, "name": d.name, "kind": d.kind} for d in vids),
                               key=lambda c: c["name"].lower())
            self.location = next((d.location_id for d in vids if d.location_id), None)
            self.devices_at = time.time()
            self.login_needed = False

    async def cameras(self):
        await self._ensure()
        return self.cams

    async def events(self, start, end):
        await self._ensure()
        now = time.time()
        now_ms = int(now * 1000)
        key = (start, end)
        hit = self.windows.get(key)
        ttl = 30 if end > now_ms - 120_000 else 300     # recent windows change; old ones only age URLs
        if hit and now - hit[0] < ttl:
            STATS.bump("window_cache_hits")
            return hit[1], hit[0]
        out, pkey = [], None
        for _ in range(MAX_PAGES):
            params = {"limit": 200, "start_time": ms_iso(start), "end_time": ms_iso(end)}
            if pkey:
                params["pagination_key"] = pkey
            body = await self._query(LOC_HIST.format(self.location), params)
            for it in body.get("items") or []:
                ev = parse_event(it, now_ms)
                if ev:
                    out.append(ev)
            pkey = body.get("pagination_key")
            if not pkey or not body.get("items"):
                break
        out.sort(key=lambda e: e["start"])
        if len(self.windows) > 64:
            self.windows = dict(sorted(self.windows.items(), key=lambda kv: kv[1][0])[-32:])
        self.windows[key] = (now, out)
        self._remember(out, now)
        return out, now

    def _remember(self, evs, now):
        for ev in evs:
            if ev["ding"] and ev["url"]:
                self.clips[ev["ding"]] = (ev["url"], now)
            if ev.get("thumb_url"):
                self.thumbs[ev["id"]] = (ev["thumb_url"], now, ev["start"], ev["end"])
        if len(self.thumbs) > 20000:
            cutoff = now - 3600
            self.thumbs = {k: v for k, v in self.thumbs.items() if v[1] > cutoff}

    async def thumb_url(self, event_id):
        """A usable signed thumbnail URL for an event, re-reading just that moment if it has expired."""
        await self._ensure()
        hit = self.thumbs.get(event_id)
        if not hit:
            return None
        if time.time() - hit[1] < CLIP_TTL:
            return hit[0]
        STATS.bump("thumb_url_refreshes")
        now = time.time()
        body = await self._query(LOC_HIST.format(self.location),
                                 {"limit": 50, "start_time": ms_iso(hit[2] - 2000), "end_time": ms_iso(hit[3] + 2000)})
        self._remember([e for e in (parse_event(it, int(now * 1000)) for it in body.get("items") or []) if e], now)
        hit = self.thumbs.get(event_id)
        return hit[0] if hit and time.time() - hit[1] < CLIP_TTL else None

    async def clip(self, ding):
        await self._ensure()
        hit = self.clips.get(ding)
        if hit and time.time() - hit[1] < CLIP_TTL:
            STATS.bump("clip_cache_hits")
            return hit[0], hit[1]
        STATS.bump("clip_resolves")
        body = await self._query(PLAY_URL.format(ding), {"disable_redirect": "true"})
        url = (body or {}).get("url")
        if url:
            if len(self.clips) > 5000:
                cutoff = time.time() - CLIP_TTL
                self.clips = {k: v for k, v in self.clips.items() if v[1] > cutoff}
            self.clips[ding] = (url, time.time())
        return url, time.time()

    def thumb_jpeg(self, event_id):
        return THUMBS.get(event_id)


class Demo:
    """Made-up cameras and clips for trying the page (and for screenshots) without a Ring account.

    Every 6 minutes someone walks Front Door -> Hall -> Kitchen -> Garage, with a little random motion
    in between. Events are a pure function of time, so any window is stable across reloads. The clips
    are a few ffmpeg test patterns made once into a cache folder and served by this service.
    """

    demo = True
    login_needed = False
    CAMS = [(101, "Front Door", "doorbell_v4", 0), (102, "Hall", "stickup_cam_mini_v2", 60),
            (103, "Kitchen", "stickup_cam_mini", 120), (104, "Garage", "stickup_cam_mini_v2", 180),
            (105, "Backyard", "floodlight_v2", 240), (106, "Driveway", "spotlight_cam", 300)]
    WALK = [(101, 0, 24), (102, 18, 20), (103, 34, 45), (104, 76, 30)]   # (cam, offset s, length s)
    CLIP_S = 60
    SLOT_MS = 360_000

    def __init__(self, cache):
        self.cache = Path(cache)
        self.cams = [{"id": i, "name": n, "kind": k} for i, n, k, _ in self.CAMS]
        self.ready = threading.Event()
        threading.Thread(target=self._make_clips, name="demo-clips", daemon=True).start()

    def _make_clips(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        for cid, name, _, hue in self.CAMS:
            mp4, jpg = self.cache / f"{cid}.mp4", self.cache / f"{cid}.jpg"
            if not mp4.exists():
                tmp = mp4.with_suffix(".tmp.mp4")
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                     f"testsrc2=size=960x540:rate=15:duration={self.CLIP_S}",
                     "-vf", f"hue=h={hue}:s=0.7,drawtext=text='{name}  (demo)':x=24:y=h-60:fontsize=36:"
                            "fontcolor=white:box=1:boxcolor=black@0.5:boxborderw=8",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
                     "-movflags", "+faststart", str(tmp)], check=True, timeout=180)
                os.replace(tmp, mp4)
            if not jpg.exists():
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "3", "-i", str(mp4), "-frames:v", "1",
                                "-vf", "scale=320:-2", "-q:v", "5", str(jpg)], check=True, timeout=60)
        self.ready.set()
        log.info("demo clips ready in %s", self.cache)

    def run(self, fn, *args):
        return fn(*args)

    def cameras(self):
        return self.cams

    def events(self, start, end):
        out = []
        for slot in range(start // self.SLOT_MS - 1, end // self.SLOT_MS + 1):
            rnd = random.Random(slot)
            base = slot * self.SLOT_MS + rnd.randint(20, 120) * 1000
            evs = [(cam, base + off * 1000, ln, True) for cam, off, ln in self.WALK]
            for _ in range(rnd.randint(1, 4)):
                evs.append((rnd.choice(self.CAMS)[0], slot * self.SLOT_MS + rnd.randint(0, 340) * 1000,
                            rnd.randint(10, 40), rnd.random() < 0.3))
            for cam, s, ln, person in evs:
                e = s + min(ln, self.CLIP_S) * 1000
                if e < start or s > end or s > time.time() * 1000:
                    continue
                eid = f"{cam}{s // 1000}"
                out.append({"id": eid, "ding": eid, "cam": cam, "start": s, "end": e, "kind": "motion",
                            "person": person, "ready": True, "url": f"demo/{cam}.mp4",
                            "url_at": int(time.time() * 1000), "thumb_url": f"demo/{cam}.jpg"})
        out.sort(key=lambda e: e["start"])
        return out, time.time()

    def clip(self, ding):
        return f"demo/{ding[:3]}.mp4", time.time()

    def thumb_jpeg(self, event_id):
        f = self.cache / f"{event_id[:3]}.jpg"
        return f.read_bytes() if self.ready.wait(30) and f.exists() else None


class Thumbs:
    """Ring's thumbnails are one raw H.264 keyframe (image/h264), which no browser shows. Decode each to a
    small JPEG with ffmpeg once, keep it in memory (LRU), and serve it as immutable."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.sem = threading.Semaphore(2)       # at most 2 ffmpeg decodes at once

    def get(self, event_id):
        with self.lock:
            if event_id in self.cache:
                self.cache.move_to_end(event_id)
                STATS.bump("thumb_cache_hits")
                return self.cache[event_id]
        url = SRC.run(SRC.thumb_url, event_id)
        if not url:
            return None
        with self.sem:
            try:
                with urllib.request.urlopen(url, timeout=THUMB_TIMEOUT) as r:
                    raw = r.read(2_000_000)
                jpg = subprocess.run(
                    ["ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0", "-frames:v", "1",
                     "-vf", "scale=320:-2", "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                    input=raw, capture_output=True, timeout=THUMB_TIMEOUT, check=True).stdout
            except Exception as e:
                STATS.bump("thumb_errors")
                log.warning("thumbnail %s failed: %s", event_id, e)
                return None
        if not jpg:
            STATS.bump("thumb_errors")
            return None
        STATS.bump("thumbs_decoded")
        with self.lock:
            self.cache[event_id] = jpg
            while len(self.cache) > THUMB_CACHE_MAX:
                self.cache.popitem(last=False)
        return jpg


THUMBS = Thumbs()
SRC = None      # RingClient or Demo, set in main()
CFG = {}


class AuthGate:
    """Optional HTTP Basic login (config `password`), with a per-address failure limit."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}

    def check(self, handler):
        pw = CFG.get("password") or ""
        if not pw:
            return True
        ip = handler.client_address[0] if handler.client_address else "?"
        now = time.time()
        with self.lock:
            recent = [t for t in self.fails.get(ip, []) if now - t < AUTH_FAIL_WINDOW]
            self.fails[ip] = recent
            if len(recent) >= AUTH_FAIL_LIMIT:
                handler._send(429, {"error": "too many failed logins, try again later"})
                return False
        hdr = handler.headers.get("Authorization", "")
        ok = False
        if hdr.startswith("Basic "):
            try:
                user, _, given = base64.b64decode(hdr[6:]).decode().partition(":")
                want_user = CFG.get("username") or ""
                ok = hmac.compare_digest(given.encode(), pw.encode()) and (
                    not want_user or hmac.compare_digest(user.encode(), want_user.encode()))
            except Exception:
                ok = False
        if ok:
            return True
        if hdr:
            STATS.bump("auth_failures")
            with self.lock:
                self.fails.setdefault(ip, []).append(now)
            log.warning("failed login from %s", ip)
        body = b'{"error":"login required"}'
        handler.send_response(401)
        handler.send_header("WWW-Authenticate", 'Basic realm="Ring timeline", charset="UTF-8"')
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return False


GATE = AuthGate()


class Handler(BaseHTTPRequestHandler):
    server_version = "ring-timeline/" + VERSION

    def log_message(self, fmt, *args):     # no access log: a reverse proxy in front usually keeps one
        pass

    def _send(self, code, body, ctype="application/json", cache="no-store", extra=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, code, msg):
        self._send(code, {"error": msg})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if GATE.check(self):
                self._route()
        except BrokenPipeError:
            pass
        except LoginRejected as e:
            self._err(503, f"Ring login problem: {e}")
        except TimeoutError:
            self._err(504, "Ring did not answer in time")
        except Exception as e:
            log.exception("request failed: %s", self.path)
            try:
                self._err(502, f"{type(e).__name__}: {e}"[:300])
            except BrokenPipeError:
                pass

    def _route(self):
        u = urlsplit(self.path)
        p, q = u.path, parse_qs(u.query)
        if p in ("/", "/index.html"):
            return self._file(WEB / "index.html", WEB)
        if p.startswith("/static/"):
            return self._file(WEB / p[len("/static/"):], WEB)
        if p.startswith("/demo/") and SRC.demo:
            SRC.ready.wait(120)
            return self._file(SRC.cache / p[len("/demo/"):], SRC.cache, cache="max-age=3600")
        if p == "/api/status":
            return self._send(200, {"version": VERSION, "demo": SRC.demo, "login_needed": SRC.login_needed,
                                    "cameras": len(SRC.cams), "apps": CFG.get("apps") or [],
                                    **STATS.snapshot()})
        if p == "/api/cameras":
            return self._send(200, SRC.run(SRC.cameras))
        if p == "/api/events":
            try:
                start, end = int(q["start"][0]), int(q["end"][0])
            except (KeyError, ValueError):
                return self._err(400, "start and end (epoch ms) required")
            if not 0 < end - start <= MAX_SPAN_MS:
                return self._err(400, "window must be 1 ms .. 24 h")
            STATS.bump("window_requests")
            evs, at = SRC.run(SRC.events, start, end)
            STATS.bump("events_served", len(evs))
            return self._send(200, {"start": start, "end": end, "fetched_at": int(at * 1000), "demo": SRC.demo,
                                    "cameras": SRC.cams, "events": [public(e) for e in evs]})
        if p == "/api/clip":
            ding = (q.get("ding") or [""])[0]
            if not ding.isdigit():
                return self._err(400, "ding id required")
            url, at = SRC.run(SRC.clip, ding)
            if not url:
                return self._err(404, "no recording for that event")
            return self._send(200, {"url": url, "url_at": int(at * 1000)})
        if p == "/api/thumb":
            eid = (q.get("id") or [""])[0]
            if not eid.isdigit():
                return self._err(400, "event id required")
            jpg = SRC.thumb_jpeg(eid)
            if not jpg:
                return self._err(404, "no thumbnail")
            return self._send(200, jpg, "image/jpeg", "private, max-age=86400, immutable")
        self._err(404, "not found")

    def _file(self, f, root, cache=None):
        f = f.resolve()
        if root.resolve() not in f.parents or not f.is_file():
            return self._err(404, "not found")
        if cache is None:
            cache = "no-cache" if f.suffix in (".html", ".js", ".css") else "max-age=86400"
        ctype = CTYPES.get(f.suffix, "application/octet-stream")
        size = f.stat().st_size
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if rng and (rng.group(1) or rng.group(2)):          # <video> seeks with Range requests
            if rng.group(1):
                a = int(rng.group(1))
                b = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
            else:
                a, b = max(0, size - int(rng.group(2))), size - 1
            if a > b or a >= size:
                return self._send(416, b"", ctype, cache, [("Content-Range", f"bytes */{size}")])
            with open(f, "rb") as fh:
                fh.seek(a)
                data = fh.read(b - a + 1)
            return self._send(206, data, ctype, cache,
                              [("Content-Range", f"bytes {a}-{b}/{size}"), ("Accept-Ranges", "bytes")])
        return self._send(200, f.read_bytes(), ctype, cache, [("Accept-Ranges", "bytes")])


def main(argv=None):
    global SRC, CFG, P
    ap = argparse.ArgumentParser(description="Ring multi-camera timeline")
    ap.add_argument("--demo", action="store_true", help="made-up cameras and clips; no Ring account needed")
    ap.add_argument("--data", default=str(HERE / "data"), help="folder with config.json and token.json")
    ap.add_argument("--port", type=int, help="override config port")
    ap.add_argument("--bind", help="override config bind address")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    P = Paths(a.data)
    CFG = load_config()
    if a.port:
        CFG["port"] = a.port
    if a.bind:
        CFG["bind"] = a.bind
    if not is_loopback(CFG["bind"]) and not CFG.get("password"):
        log.error("Refusing to listen on %s without a password: anyone who can reach it would see your "
                  "cameras. Set \"password\" in %s, or bind to 127.0.0.1 behind a reverse proxy with its own login.",
                  CFG["bind"], P.config)
        return 2
    SRC = Demo(Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ring-timeline-demo") if a.demo \
        else RingClient(CFG.get("user_agent") or DEFAULT_UA)
    srv = ThreadingHTTPServer((CFG["bind"], int(CFG["port"])), Handler)
    srv.daemon_threads = True
    log.info("ring-timeline %s%s on http://%s:%s/", VERSION, " (DEMO)" if a.demo else "", CFG["bind"], CFG["port"])
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
