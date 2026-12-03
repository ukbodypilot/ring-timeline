# ring-timeline

**See every Ring camera on one scrubbable timeline, so you can follow someone from camera to camera.**

The Ring app shows history one camera at a time, so following someone through the house means
jumping between cameras and lining up timestamps in your head. This puts every camera on one
timeline instead: drag the playhead and every tile shows what its camera saw at that moment.

![Six demo cameras: two recording at the playhead, the timeline zoomed in below, a thumbnail on hover](docs/screenshot.png)

- **One playhead for all cameras.** Each tile plays its camera's clip at the playhead time, and the
  ones recording light up. ⏮ ⏭ jump to the previous/next clip on any camera, and *Skip gaps* plays
  through quiet stretches. Speeds from 0.5x to 4x.
- **One lane per camera.** Scroll to zoom in to a few seconds, drag to pan, hover a clip for its thumbnail.
- **Nothing stored.** No recording and no video cache. The page asks Ring for a time window and plays
  Ring's own clips straight from Ring's servers. This service only handles the clip list.
- **Smooth switching.** Each tile loads its camera's next clip in the background, so reaching it is instant.
- **Bookmarkable.** The URL holds the window, playhead and camera selection.
- **Works on a phone.**

> **Unofficial.** This uses Ring's private API through
> [python-ring-doorbell](https://github.com/python-ring-doorbell/python-ring-doorbell), like Home
> Assistant's Ring integration and ring-mqtt. It isn't affiliated with or endorsed by Ring or Amazon,
> and Ring can change the API without notice. Use it with your own account, at your own risk.

## Try it without a Ring account

```bash
git clone https://github.com/ukbodypilot/ring-timeline && cd ring-timeline
python3 ring_timeline.py --demo        # then open http://127.0.0.1:9878/
```

Demo mode makes up six cameras and a person walking past them every few minutes. The first run
spends ~20 s making test clips with `ffmpeg`. It needs no Python packages.

## Install

You need Python 3.11+, `ffmpeg` on the PATH, and a Ring subscription that keeps recordings (a plan
with video history).

```bash
git clone https://github.com/ukbodypilot/ring-timeline && cd ring-timeline
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -I auth.py            # Ring email, password (hidden), 2FA code
.venv/bin/python -I ring_timeline.py   # http://127.0.0.1:9878/
```

`auth.py` saves only the OAuth token, to `data/token.json` (mode 600), never your password. The
login shows up in the Ring app under *Control Center → Authorized Client Devices*, where you can
revoke it. Give each tool its own login: Ring issues a new token on every refresh, so two programs
sharing one keep logging each other out.

To run it as a service, see [`deploy/ring-timeline.service`](deploy/ring-timeline.service) (a systemd user unit).

## Configuration

Optional: `data/config.json` (see [`config.example.json`](config.example.json)).

| Key | Default | |
|---|---|---|
| `port` | `9878` | |
| `bind` | `127.0.0.1` | Any other address needs `password`, or the service won't start. |
| `password` | empty | Turns on an HTTP Basic login. Failed attempts are rate-limited per address. |
| `username` | empty | If set, the login must also use this username. |
| `user_agent` | `ring-timeline/1.0` | The login's name in the Ring app. Changing it means running `auth.py` again. |
| `apps` | `[]` | `[{"name", "url"}]` links for an Apps menu in the top bar. |

**Remote access:** keep `bind` at `127.0.0.1` and put it behind a reverse proxy that has its own login
and HTTPS. Under a path prefix it works as-is, since every URL in the page is relative. Basic auth
over plain HTTP sends the password readably, so only use `password` on a network you trust, or behind HTTPS.

## Using it

- **Window:** ◀ ▶, a date, *Now*, and a length from 15 min to 24 h. A window that ends now picks up new clips every minute.
- **Cameras:** click to toggle. The number is how many clips each camera has in the window.
  *Hide idle cameras* (on by default, remembered per browser) hides selected cameras with no clips
  and tells you how many it hid.
- **Timeline:** drag a lane to scrub, scroll to zoom, drag the time axis to pan, double-click it to
  show the whole window. Hover a clip for its thumbnail.
- **Ignore a camera:** tick the box on its lane (remembered per browser). Its clips still show,
  dimmed, but *Skip gaps* and ⏮ ⏭ pass over them. Useful for a camera that records constantly.
- **Keys:** space = play/pause, ← → = 5 s (Shift = 30 s), `[` `]` = previous/next clip on any shown
  camera, Esc = leave the large view.
- **Tiles:** click one to make it large, double-click for full screen, 🔇 to hear that one camera.

<img src="docs/phone.png" alt="The same page on a phone" width="300">

## How it works

- **Clip list:** `GET /api/events?start=&end=` (epoch ms) makes one paged call to Ring's location-wide
  history, `/evm/v2/history/locations/<id>`. It returns every camera's clips with start/end times
  and a signed MP4 URL, so there's no per-clip lookup. Results are kept in memory for 30 s (recent
  windows) to 5 min (older ones).
- **Video:** the browser plays those URLs directly. They allow seeking and expire after ~15 min. The
  page swaps in a fresh one from `GET /api/clip?ding=` before using an old one.
- **Thumbnails:** Ring sends each one as a single raw H.264 frame (`image/h264`), which browsers can't
  show. `GET /api/thumb?id=` decodes it to a 320 px JPEG with `ffmpeg` (at most two at once) and keeps
  the last 600 in memory.
- **Status:** `GET /api/status` has counters (Ring calls and errors, cache hits, token refreshes,
  thumbnails, failed logins). In the browser console, `window.__ring.stats` counts preload swaps
  against cold loads.

## Limits

- **Gaps.** Ring records on motion only unless you have 24/7 recording (Ring Premium, wired cameras),
  so a camera that saw nothing has nothing to show.
- **Sync.** Cameras line up to within about a second. Clip times come from Ring and include its pre-roll.
- **No live view.** This is for recorded clips only.

## Tests

```bash
python3 -I tests/test_core.py          # stdlib only; no Ring account or network
```

## Licence

MIT. Bundled fonts are SIL OFL; see [THIRD_PARTY.md](THIRD_PARTY.md).
