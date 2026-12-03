# ring-timeline

One page that shows several Ring cameras on a shared, scrubbable timeline, so you can follow
something from camera to camera. Nothing is recorded or cached on disk: each time window is one
paged call to Ring's location-wide event history, and the browser plays Ring's own signed MP4
URLs straight from Ring's CDN.

- Service: `ring-timeline` (systemd **user** unit), `127.0.0.1:9878`, proxied by the radio
  gateway at `/ring/` behind the gateway login.
- Login: `.venv/bin/python -I auth.py` in a real terminal (email, hidden password, 2FA code).
  Only the OAuth token is saved (`data/token.json`, mode 600). In the Ring app's Control Center
  it shows up as `ring-spike`, the name the login was first made with.
- Config: `data/config.json` (`port`, `bind`, `apps` for the Apps menu).
- Status/counters: `GET /api/status`.
- Thumbnails: Ring sends each as one raw H.264 frame, which browsers can't show. The service decodes it
  to a 320 px JPEG with `ffmpeg` the first time it's asked for (at most 2 at once) and keeps the last 600 in memory.

## Using it
- Window: ◀ ▶ / date / Now / length (15 min to 24 h). A window ending "now" picks up new clips every minute.
- Cameras: toggle the buttons (number = clips in the window). *Hide idle cameras* (on by default, remembered
  per browser) hides selected cameras with no clips in the window and says how many it hid.
- Play/scrub: drag on any lane. Wheel over the timeline zooms; drag the time axis to pan; double-click it to show the whole window.
  *Skip gaps* jumps over stretches where no shown camera recorded.
- ⏮ ⏭ / `[` `]`: previous/next clip start on any shown camera. Space = play/pause, ←/→ = 5 s (Shift = 30 s).
- Hover over a clip bar for its thumbnail, camera, time and length.
- Each tile loads its camera's next clip into a second, hidden `<video>` (when it starts within 20 s ×
  speed, or when it's where *Skip gaps* / ⏭ will land), so reaching it is a swap instead of a fresh load.
  Counters: `window.__ring.stats` in the browser console.
- Click a tile to make it large (Esc to go back), double-click for full screen, 🔇 to hear that one camera.
- The URL hash keeps the window, playhead and cameras, so a moment can be bookmarked.

## Limits
- Ring records on motion only unless the account has 24/7 recording (Premium), so cameras have gaps.
- Clip times come from Ring and include its pre-roll. Cameras line up to within about a second.
- Uses Ring's unofficial API (python-ring-doorbell); Ring can change it.
