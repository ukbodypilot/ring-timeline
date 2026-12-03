#!/usr/bin/env python3
"""Ring multi-camera timeline: one page, every camera on a shared scrub timeline.

Nothing is recorded or cached on disk. The page asks this service for a time window; the service makes
one paged call to Ring's location-wide event history (/evm/v2/history/locations/<id>), which returns every
camera's clips with start/end times AND a signed MP4 URL on Ring's CDN. The browser plays those URLs
directly (no auth, Range/206, ~15 min expiry), so video never passes through this box.

Serves on 127.0.0.1 only; the radio gateway proxies it at /ring/ behind its own login.

    .venv/bin/python -I ring_timeline.py            # data/token.json from auth.py
"""
import asyncio
import json
import logging
import os
import subprocess
import threading
import time
import urllib.request
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ring_doorbell import Auth, AuthenticationError, Ring

VERSION = "0.2.0"
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
WEB = HERE / "web"
TOKEN = DATA / "token.json"
HWID = DATA / "hardware_id"
CONFIG = DATA / "config.json"
UA = "ring-spike/0.1"           # keep: Ring ties the token to user agent + hardware id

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

log = logging.getLogger("ring-timeline")

CTYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
          ".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
          ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json"}


def load_config():
    cfg = {"port": 9878, "bind": "127.0.0.1", "apps": []}
    try:
        cfg.update(json.loads(CONFIG.read_text()))
    except FileNotFoundError:
        pass
    except Exception as e:      # a broken config must not stop the service
        log.warning("config.json unreadable: %s", e)
    return cfg


def iso_ms(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def ms_iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def save_token(tok):
    tmp = TOKEN.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok))
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN)
    STATS.bump("token_refreshes")
    log.info("token refreshed and saved")


class Stats:
    """Counters for /api/status (instrumented from the first commit)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.c = {"ring_calls": 0, "ring_errors": 0, "window_requests": 0, "window_cache_hits": 0,
                  "events_served": 0, "clip_resolves": 0, "clip_cache_hits": 0, "token_refreshes": 0,
                  "http_timeouts": 0, "thumbs_decoded": 0, "thumb_cache_hits": 0, "thumb_errors": 0,
                  "thumb_url_refreshes": 0}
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


class RingClient:
    """Owns the one Ring login, on its own asyncio loop thread. HTTP threads call run()."""

    def __init__(self):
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

    async def _query(self, url, params):
        STATS.bump("ring_calls")
        async with self.sem:
            try:
                r = await asyncio.wait_for(self.ring.async_query(url, extra_params=params), RING_TIMEOUT)
            except AuthenticationError as e:
                self.login_needed = True
                STATS.err(f"login rejected: {e}")
                raise
            except Exception as e:
                STATS.err(repr(e))
                raise
        STATS.ok()
        return r.json()

    async def _ensure(self):
        if self.sem is None:
            self.sem = asyncio.Semaphore(2)
        if self.ring is None:
            if not TOKEN.exists():
                self.login_needed = True
                raise RuntimeError("no Ring login: run auth.py")
            self.auth = Auth(UA, json.loads(TOKEN.read_text()), save_token,
                             hardware_id=HWID.read_text().strip())
            self.ring = Ring(self.auth)
        if time.time() - self.devices_at > DEVICE_TTL or not self.cams:
            STATS.bump("ring_calls")
            try:
                await asyncio.wait_for(self.ring.async_update_data(), RING_TIMEOUT * 2)
            except AuthenticationError as e:
                self.login_needed = True
                STATS.err(f"login rejected: {e}")
                raise
            except Exception as e:
                STATS.err(repr(e))
                raise
            vids = list(self.ring.devices().video_devices)
            self.cams = sorted(({"id": d.device_api_id, "name": d.name, "kind": d.kind} for d in vids),
                               key=lambda c: c["name"].lower())
            self.location = next((d.location_id for d in vids if d.location_id), None)
            self.devices_at = time.time()
            self.login_needed = False
            STATS.ok()

    async def cameras(self):
        await self._ensure()
        return self.cams

    @staticmethod
    def _parse(it, now_ms):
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
                ev = self._parse(it, now_ms)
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
        self._remember([e for e in (self._parse(it, int(now * 1000)) for it in body.get("items") or []) if e], now)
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


RING = RingClient()
CFG = load_config()


class Thumbs:
    """Ring's thumbnails are one raw H.264 keyframe (image/h264), which no browser shows. Decode each to a
    small JPEG with ffmpeg once, keep it in memory (LRU), and serve it as immutable."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.sem = threading.Semaphore(2)       # at most 2 ffmpeg decodes at once (quiet fan)

    def get(self, event_id):
        with self.lock:
            if event_id in self.cache:
                self.cache.move_to_end(event_id)
                STATS.bump("thumb_cache_hits")
                return self.cache[event_id]
        url = RING.run(RING.thumb_url, event_id)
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


def public(ev):
    return {k: v for k, v in ev.items() if k != "thumb_url"} | {"thumb": bool(ev.get("thumb_url"))}


class Handler(BaseHTTPRequestHandler):
    server_version = "ring-timeline/" + VERSION

    def log_message(self, fmt, *args):     # access log off: the gateway already logs /ring/ hits
        pass

    def _send(self, code, body, ctype="application/json", cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg):
        self._send(code, {"error": msg})

    def do_GET(self):
        try:
            self._route()
        except BrokenPipeError:
            pass
        except AuthenticationError:
            self._err(401, "Ring login rejected: run auth.py again")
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
            return self._static("index.html")
        if p.startswith("/static/"):
            return self._static(p[len("/static/"):])
        if p == "/api/status":
            return self._send(200, {"version": VERSION, "login_needed": RING.login_needed,
                                    "cameras": len(RING.cams), "apps": CFG.get("apps") or [],
                                    **STATS.snapshot()})
        if p == "/api/cameras":
            return self._send(200, RING.run(RING.cameras))
        if p == "/api/events":
            try:
                start, end = int(q["start"][0]), int(q["end"][0])
            except (KeyError, ValueError):
                return self._err(400, "start and end (epoch ms) required")
            if not 0 < end - start <= MAX_SPAN_MS:
                return self._err(400, "window must be 1 ms .. 24 h")
            STATS.bump("window_requests")
            evs, at = RING.run(RING.events, start, end)
            STATS.bump("events_served", len(evs))
            return self._send(200, {"start": start, "end": end, "fetched_at": int(at * 1000),
                                    "cameras": RING.cams, "events": [public(e) for e in evs]})
        if p == "/api/thumb":
            eid = (q.get("id") or [""])[0]
            if not eid.isdigit():
                return self._err(400, "event id required")
            jpg = THUMBS.get(eid)
            if not jpg:
                return self._err(404, "no thumbnail")
            return self._send(200, jpg, "image/jpeg", "private, max-age=86400, immutable")
        if p == "/api/clip":
            ding = (q.get("ding") or [""])[0]
            if not ding.isdigit():
                return self._err(400, "ding id required")
            url, at = RING.run(RING.clip, ding)
            if not url:
                return self._err(404, "no recording for that event")
            return self._send(200, {"url": url, "url_at": int(at * 1000)})
        self._err(404, "not found")

    def _static(self, rel):
        f = (WEB / rel).resolve()
        if WEB.resolve() not in f.parents or not f.is_file():
            return self._err(404, "not found")
        cache = "no-cache" if f.suffix in (".html", ".js", ".css") else "max-age=86400"
        self._send(200, f.read_bytes(), CTYPES.get(f.suffix, "application/octet-stream"), cache)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    srv = ThreadingHTTPServer((CFG["bind"], int(CFG["port"])), Handler)
    srv.daemon_threads = True
    log.info("ring-timeline %s on http://%s:%s/", VERSION, CFG["bind"], CFG["port"])
    srv.serve_forever()


if __name__ == "__main__":
    main()
