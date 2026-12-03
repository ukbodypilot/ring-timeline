# Changelog

## [1.1.0] - 2026-12-03

- **Ignore a camera** with the checkbox on its timeline lane (remembered per browser). Its clips
  still show, dimmed, but *Skip gaps*, ⏮ ⏭ and the recording count pass over them. Handy for a
  camera that records all day, e.g. one watching an animal.

## [1.0.0] - 2026-12-03

First public release.

- One page with every Ring camera on a shared, scrubbable timeline: synced video tiles, one lane per
  camera, zoom and pan, previous/next clip on any camera, *Skip gaps*, 0.5x to 4x, bookmarkable URL.
- Nothing recorded or cached on disk: one paged call to Ring's location-wide event history per window,
  and the browser plays Ring's signed MP4 URLs straight from Ring's CDN.
- Each tile preloads its camera's next clip into a second `<video>`, so reaching it is a swap.
- Hover thumbnails: Ring's raw H.264 thumbnail frames decoded to JPEG with ffmpeg and kept in memory.
- *Hide idle cameras* (with a count of what it hid).
- `--demo`: made-up cameras and clips, no Ring account needed.
- Optional HTTP Basic password; refuses to listen beyond localhost without one. Failed logins are
  rate-limited per address.
- `user_agent` setting (the login's name in the Ring app).
- `/api/status` counters; stdlib-only tests and CI.
