/* Ring timeline: one master clock drives every camera tile and the timeline.
   Clips are Ring's own signed MP4 URLs (played straight from Ring's CDN; they expire after ~15 min,
   so a stale one is swapped for a fresh one from api/clip before it's used). All URLs are relative so
   the page works both directly and under the gateway's /ring/ proxy. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const URL_FRESH_MS = 11 * 60 * 1000;       // Ring signs URLs for 900 s; refresh well before that
  const SEEK_TOL_PLAY = 0.7, SEEK_TOL_PAUSE = 0.08;
  const PRELOAD_AHEAD_MS = 20000;            // load a camera's next clip this far (x speed) before it starts

  const S = {
    cams: [],                // [{id, name, kind}]
    sel: new Set(),          // selected camera ids
    events: [], byCam: new Map(),
    win: { start: 0, end: 0 }, view: { start: 0, end: 0 },
    span: 60, live: true,    // live = the window ends "now" and refreshes
    t: 0, playing: false, speed: 1,
    focus: null, audio: null,
    tiles: new Map(),        // cam id -> tile state
    loading: false, lastFrame: 0, fetchedAt: 0, evById: new Map(),
    stats: { swaps: 0, coldLoads: 0, preloads: 0 },     // window.__ring.stats in the console
    // cameras whose clips Skip gaps / prev-next / the count ignore (still shown); remembered per browser
    ignored: new Set(JSON.parse(localStorage.getItem("ringIgnored") || "[]")),
  };
  window.__ring = S;

  // ---------- helpers ----------
  const fmtT = (ms) => new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const fmtHM = (ms) => new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const fmtDur = (s) => (s < 90 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`);
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  function toast(msg, err) {
    const el = $("toast"); el.textContent = msg; el.className = "toast" + (err ? " err" : ""); el.hidden = false;
    clearTimeout(toast._t); toast._t = setTimeout(() => (el.hidden = true), err ? 6000 : 2500);
  }
  async function getJSON(url) {
    const r = await fetch(url, { cache: "no-store" });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    return j;
  }
  function localInput(ms) {
    const d = new Date(ms - new Date(ms).getTimezoneOffset() * 60000);
    return d.toISOString().slice(0, 16);
  }

  // ---------- state <-> URL hash ----------
  function readHash() {
    const h = new URLSearchParams(location.hash.slice(1));
    if (h.get("span")) S.span = +h.get("span") || 60;
    if (h.get("end")) { S.live = false; S.win.end = +h.get("end"); }
    if (h.get("t")) S.t = +h.get("t");
    if (h.get("cams")) S.hashCams = h.get("cams").split(",").map(Number);
  }
  let hashTimer = 0;
  function writeHash() {
    clearTimeout(hashTimer);
    hashTimer = setTimeout(() => {
      const h = new URLSearchParams();
      h.set("span", S.span);
      if (!S.live) h.set("end", S.win.end);
      h.set("t", Math.round(S.t));
      if (S.sel.size !== S.cams.length) h.set("cams", [...S.sel].join(","));
      history.replaceState(null, "", "#" + h.toString());
    }, 400);
  }

  // ---------- data ----------
  async function loadWindow(keepT) {
    if (S.loading) return;
    S.loading = true; $("reload").disabled = true;
    if (S.live) S.win.end = Date.now();
    S.win.start = S.win.end - S.span * 60000;
    try {
      const j = await getJSON(`api/events?start=${Math.round(S.win.start)}&end=${Math.round(S.win.end)}`);
      if (!S.cams.length || j.cameras.length !== S.cams.length) setCams(j.cameras);
      S.events = j.events; S.fetchedAt = j.fetched_at;
      S.evById = new Map(S.events.map((e) => [e.id, e]));
      S.byCam = new Map();
      for (const c of S.cams) S.byCam.set(c.id, []);
      for (const e of S.events) (S.byCam.get(e.cam) || S.byCam.set(e.cam, []).get(e.cam)).push(e);
      if (!keepT || S.t < S.win.start || S.t > S.win.end) {
        const last = S.events[S.events.length - 1];
        S.t = last ? Math.max(S.win.start, last.start) : S.win.start;
      }
      if (!keepT || !S.view.end) S.view = { ...S.win };
      else S.view = { start: Math.max(S.view.start, S.win.start), end: Math.min(Math.max(S.view.end, S.view.start + 1000), S.win.end) };
      $("winEnd").value = localInput(S.win.end);
      buildCamButtons(); buildLayout(); render(true);
    } catch (e) {
      toast("Couldn't load events: " + e.message, true);
      setLamp("err", "Ring error");
    } finally {
      S.loading = false; $("reload").disabled = false;
    }
  }

  function setCams(cams) {
    S.cams = cams;
    if (S.hashCams) { S.sel = new Set(S.hashCams.filter((id) => cams.some((c) => c.id === id))); S.hashCams = null; }
    else if (!S.sel.size) S.sel = new Set(cams.map((c) => c.id));
  }

  async function freshUrl(ev) {
    if (ev.url && Date.now() - ev.url_at < URL_FRESH_MS) return ev.url;
    if (!ev.ding) return null;
    const j = await getJSON(`api/clip?ding=${ev.ding}`);
    ev.url = j.url; ev.url_at = Date.now();
    return ev.url;
  }

  // ---------- lookup ----------
  function clipAt(cam, t) {
    const list = S.byCam.get(cam) || [];
    let found = null;
    for (const e of list) { if (e.start > t) break; if (t < e.end) found = e; }   // latest-starting clip wins on overlap
    return found;
  }
  function nextStart(t, cams) {
    let best = null;
    for (const e of S.events) if (cams.has(e.cam) && e.start > t + 300) { best = e.start; break; }
    return best;
  }
  function prevStart(t, cams) {
    let best = null;
    for (const e of S.events) { if (e.start >= t - 1000) break; if (cams.has(e.cam)) best = e.start; }
    return best;
  }
  // the cameras that drive navigation: shown, and not ignored
  function followed() { return new Set([...S.tiles.keys()].filter((id) => !S.ignored.has(id))); }
  function setIgnored(id, on) {
    on ? S.ignored.add(id) : S.ignored.delete(id);
    localStorage.setItem("ringIgnored", JSON.stringify([...S.ignored]));
    for (const lane of $("lanes").children) lane.classList.toggle("ignored", S.ignored.has(+lane.dataset.cam));
    for (const [cid, t] of S.tiles) t.el.classList.toggle("ignored", S.ignored.has(cid));
    render(false);
  }

  function shownCams() {
    const active = $("activeOnly").checked;
    return S.cams.filter((c) => S.sel.has(c.id) && (!active || (S.byCam.get(c.id) || []).length));
  }

  // ---------- camera buttons ----------
  function buildCamButtons() {
    const box = $("cams"); box.innerHTML = "";
    for (const c of S.cams) {
      const n = (S.byCam.get(c.id) || []).length;
      const b = document.createElement("button");
      b.className = "rb rb-sm" + (S.sel.has(c.id) ? " rb-active" : "") + (n ? "" : " none");
      b.innerHTML = `${esc(c.name)}<span class="n">${n}</span>`;
      b.title = `${c.name}: ${n} clip${n === 1 ? "" : "s"} in this window` +
        (!n && S.sel.has(c.id) && $("activeOnly").checked ? " (hidden by 'Hide idle cameras')" : "");
      b.onclick = () => { S.sel.has(c.id) ? S.sel.delete(c.id) : S.sel.add(c.id); buildCamButtons(); buildLayout(); render(true); writeHash(); };
      box.appendChild(b);
    }
  }
  function esc(s) { return String(s).replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[ch])); }

  // ---------- tiles + lanes ----------
  function buildLayout() {
    const cams = shownCams();
    const grid = $("grid");
    // drop tiles that are no longer shown
    for (const [id, tile] of S.tiles) if (!cams.some((c) => c.id === id)) {
      for (const v of tile.vids) { v.removeAttribute("src"); v.load(); }
      tile.el.remove(); S.tiles.delete(id);
    }
    const hidden = S.cams.filter((c) => S.sel.has(c.id) && !(S.byCam.get(c.id) || []).length).length;
    $("hiddenN").textContent = $("activeOnly").checked && hidden ? `(${hidden} hidden)` : "";
    for (const c of cams) if (!S.tiles.has(c.id)) S.tiles.set(c.id, makeTile(c));
    for (const [cid, t] of S.tiles) t.el.classList.toggle("ignored", S.ignored.has(cid));
    for (const c of cams) grid.appendChild(S.tiles.get(c.id).el);   // keep camera order
    if (S.focus && !S.tiles.has(S.focus)) S.focus = null;
    grid.classList.toggle("focus", !!S.focus);
    for (const [id, tile] of S.tiles) tile.el.classList.toggle("focused", id === S.focus);
    fitGrid();

    const lanes = $("lanes"); lanes.innerHTML = "";
    for (const c of cams) {
      const lane = document.createElement("div");
      lane.className = "lane" + (S.ignored.has(c.id) ? " ignored" : ""); lane.dataset.cam = c.id;
      lane.innerHTML = `<label class="lab" title="Tick to ignore ${esc(c.name)}: its clips still show, but Skip gaps and ⏮ ⏭ pass over them">` +
        `<input type="checkbox" class="ign"${S.ignored.has(c.id) ? " checked" : ""}><span>${esc(c.name)}</span></label><div class="track"></div>`;
      lane.querySelector(".ign").addEventListener("change", (e) => setIgnored(c.id, e.target.checked));
      lanes.appendChild(lane);
    }
    drawClips();
    fitGrid();
  }

  function fitGrid() {
    const grid = $("grid");
    const n = S.focus ? 1 : Math.max(1, S.tiles.size);
    const W = grid.clientWidth, H = grid.clientHeight, gap = 8;
    let best = { cols: 1, w: 0 };
    for (let cols = 1; cols <= n; cols++) {
      const rows = Math.ceil(n / cols);
      const w = Math.min((W - gap * (cols - 1)) / cols, ((H - gap * (rows - 1)) / rows) * 16 / 9);
      if (w > best.w) best = { cols, w };
    }
    // explicit rows: aspect-ratio tiles in auto rows overflowed the grid and covered the transport bar
    const w = Math.max(100, Math.floor(best.w)), rows = Math.ceil(n / best.cols);
    grid.style.gridTemplateColumns = `repeat(${best.cols}, ${w}px)`;
    grid.style.gridTemplateRows = `repeat(${rows}, ${Math.floor((w * 9) / 16)}px)`;
  }

  // Each tile has two <video>s: the one on show and a standby that loads the camera's next clip in the
  // background, so reaching that clip is a swap instead of a fresh fetch.
  function makeTile(c) {
    const el = document.createElement("div"); el.className = "tile idle";
    el.innerHTML = `<video muted playsinline preload="auto"></video><video class="standby" muted playsinline preload="auto"></video>
      <div class="cap"><b>${esc(c.name)}</b><span class="st"></span></div>
      <div class="msg"></div>
      <button class="rb rb-sm mute" title="Hear this camera (one at a time)">🔇</button>`;
    const vids = [...el.querySelectorAll("video")];
    const tile = { cam: c.id, el, vids, act: 0, st: el.querySelector(".st"), msg: el.querySelector(".msg"),
                   muteBtn: el.querySelector(".mute"), ev: null, retried: false, pendingSeek: null,
                   get video() { return this.vids[this.act]; }, get spare() { return this.vids[1 - this.act]; } };
    for (const v of vids) {
      v._ev = null;
      v.addEventListener("loadedmetadata", () => {
        if (v === tile.video) { el.classList.remove("busy"); syncTile(tile, true); }
        else v.currentTime = 0;                          // standby: decode the first frame now
      });
      v.addEventListener("seeked", () => {
        if (v === tile.video && tile.pendingSeek != null) { const s = tile.pendingSeek; tile.pendingSeek = null; v.currentTime = s; }
      });
      v.addEventListener("waiting", () => { if (v === tile.video) el.classList.add("busy"); });
      for (const evn of ["playing", "canplay", "seeked", "pause"])
        v.addEventListener(evn, () => { if (v === tile.video) el.classList.remove("busy"); });
      v.addEventListener("error", async () => {
        if (v !== tile.video) { v._ev = null; v.removeAttribute("src"); return; }   // a failed preload just isn't used
        el.classList.remove("busy");
        const ev = tile.ev;
        if (!ev || tile.retried) return;
        tile.retried = true; ev.url = null;               // probably an expired signature: get a fresh one
        try { const u = await freshUrl(ev); if (u && tile.ev === ev) { v._ev = ev; v.src = u; } } catch (e) { /* shown as no clip */ }
      });
    }
    el.addEventListener("click", (e) => {
      if (e.target === tile.muteBtn) return;
      S.focus = S.focus === c.id ? null : c.id; buildLayout(); render(true);
    });
    el.addEventListener("dblclick", () => { if (el.requestFullscreen) el.requestFullscreen(); });
    tile.muteBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      S.audio = S.audio === c.id ? null : c.id;
      for (const t of S.tiles.values()) {
        for (const v of t.vids) v.muted = t.cam !== S.audio;
        t.muteBtn.textContent = t.cam === S.audio ? "🔊" : "🔇";
      }
    });
    return tile;
  }

  function swapTo(tile) {
    const old = tile.video;
    tile.act = 1 - tile.act;
    old.pause(); old.classList.add("standby"); tile.video.classList.remove("standby");
    tile.video.muted = tile.cam !== S.audio;
    S.stats.swaps++;
  }

  async function loadClip(tile, ev) {
    tile.retried = false;
    if (tile.spare._ev === ev && tile.spare.getAttribute("src")) {      // preloaded: just swap
      swapTo(tile);
      if (tile.video.readyState >= 1) syncTile(tile, true); else tile.el.classList.add("busy");
      return;
    }
    S.stats.coldLoads++;
    tile.el.classList.add("busy");
    try {
      const u = await freshUrl(ev);
      if (tile.ev !== ev) return;                       // scrubbed elsewhere meanwhile
      if (!u) { tile.el.classList.remove("busy"); tile.msg.textContent = "Recording not ready yet"; return; }
      tile.video._ev = ev;
      tile.video.src = u;
      tile.video.playbackRate = S.speed;
    } catch (e) {
      tile.el.classList.remove("busy");
      if (tile.ev === ev) tile.msg.textContent = "Couldn't get this clip: " + e.message;
    }
  }

  // Load this camera's next clip into the standby <video> when it's close, or when it's the clip that
  // Skip gaps / the next-clip button will land on.
  function preload(tile) {
    const list = S.byCam.get(tile.cam) || [];
    const cand = list.find((e) => e.start > S.t && e !== tile.ev);
    if (!cand || !cand.ready || tile.spare._ev === cand) return;
    const near = cand.start - S.t <= PRELOAD_AHEAD_MS * Math.max(1, S.speed);
    const landing = cand.start === nextStart(S.t, followed());
    if (!near && !landing) return;
    const v = tile.spare;
    v._ev = cand;
    S.stats.preloads++;
    freshUrl(cand).then((u) => { if (u && v._ev === cand && v !== tile.video) { v.src = u; } }).catch(() => { v._ev = null; });
  }

  function syncTile(tile, force) {
    const ev = clipAt(tile.cam, S.t);
    let v = tile.video;
    tile.el.classList.toggle("live", !!ev);
    tile.el.classList.toggle("idle", !ev);
    if (!ev) {
      if (tile.ev) { tile.ev = null; if (!v.paused) v.pause(); }
      tile.el.classList.remove("busy");
      const nx = (S.byCam.get(tile.cam) || []).find((e) => e.start > S.t);
      const pv = [...(S.byCam.get(tile.cam) || [])].reverse().find((e) => e.end <= S.t);
      tile.st.textContent = "";
      tile.msg.textContent = nx ? `Next clip in ${fmtDur((nx.start - S.t) / 1000)}`
                           : pv ? `Last clip ${fmtDur((S.t - pv.end) / 1000)} ago` : "No clips in this window";
      preload(tile);
      return;
    }
    const off = (S.t - ev.start) / 1000;
    tile.st.textContent = `${fmtDur(off)} / ${fmtDur((ev.end - ev.start) / 1000)}${ev.person ? " · person" : ""}`;
    if (tile.ev !== ev) { tile.ev = ev; loadClip(tile, ev); return; }
    v = tile.video;
    preload(tile);
    if (v.readyState < 1 || v._ev !== ev) return;
    const want = clamp(off, 0, (v.duration || 1e9) - 0.05);
    const tol = S.playing ? SEEK_TOL_PLAY : SEEK_TOL_PAUSE;
    if (force || Math.abs(v.currentTime - want) > tol) {
      if (v.seeking) tile.pendingSeek = want; else v.currentTime = want;
    }
    if (v.playbackRate !== S.speed) v.playbackRate = S.speed;
    if (S.playing && v.paused) v.play().catch(() => {});
    if (!S.playing && !v.paused) v.pause();
  }

  // ---------- timeline drawing ----------
  const xOf = (t) => ((t - S.view.start) / (S.view.end - S.view.start)) * 100;
  function drawClips() {
    const vs = S.view.start, ve = S.view.end;
    for (const lane of $("lanes").children) {
      const track = lane.lastChild; track.innerHTML = "";
      const list = S.byCam.get(+lane.dataset.cam) || [];
      const frag = document.createDocumentFragment();
      for (const e of list) {
        if (e.end < vs || e.start > ve) continue;
        const d = document.createElement("div");
        d.className = "clip" + (e.person ? " person" : "") + (e.ready ? "" : " pending");
        const l = xOf(e.start), r = xOf(e.end);
        d.style.left = l + "%"; d.style.width = Math.max(0.15, r - l) + "%";
        d.dataset.id = e.id;
        frag.appendChild(d);
      }
      track.appendChild(frag);
    }
    drawAxis();
  }
  function drawAxis() {
    const ax = $("axis"); ax.innerHTML = "";
    const span = S.view.end - S.view.start;
    const steps = [5e3, 10e3, 30e3, 60e3, 120e3, 300e3, 600e3, 900e3, 1800e3, 3600e3, 7200e3, 10800e3];
    const step = steps.find((s) => span / s <= Math.max(3, ax.clientWidth / 90)) || 21600e3;
    const showSec = step < 60e3;
    for (let t = Math.ceil(S.view.start / step) * step; t <= S.view.end; t += step) {
      const d = document.createElement("div"); d.className = "tk"; d.style.left = xOf(t) + "%";
      d.textContent = showSec ? fmtT(t) : fmtHM(t);
      ax.appendChild(d);
    }
  }
  function drawPlayhead() {
    const ax = $("axis"), tl = $("tl");
    const x = xOf(S.t);
    const ph = $("playhead");
    if (x < 0 || x > 100) { ph.style.display = "none"; }
    else {
      ph.style.display = "";
      const a = ax.getBoundingClientRect(), r = tl.getBoundingClientRect();
      ph.style.left = (a.left - r.left + (a.width * x) / 100 - 1) + "px";
    }
    $("clock").textContent = fmtT(S.t);
    for (const lane of $("lanes").children) lane.classList.toggle("live", !!clipAt(+lane.dataset.cam, S.t));
  }

  function render(force) {
    for (const tile of S.tiles.values()) syncTile(tile, force);
    drawPlayhead();
    $("play").textContent = S.playing ? "❚❚" : "▶";
    const act = [...S.tiles.values()].filter((t) => t.ev && !S.ignored.has(t.cam)).length;
    const nIgn = [...S.tiles.keys()].filter((id) => S.ignored.has(id)).length;
    $("hint").textContent = !S.events.length ? "No clips in this window"
      : `${act} of ${S.tiles.size - nIgn} cameras recording at the playhead` + (nIgn ? ` (${nIgn} ignored)` : "");
  }

  // ---------- clock ----------
  function frame(now) {
    const dt = S.lastFrame ? Math.min(now - S.lastFrame, 250) : 0;
    S.lastFrame = now;
    if (S.playing) {
      S.t += dt * S.speed;
      const fol = followed();
      if ($("skipGaps").checked && ![...fol].some((id) => clipAt(id, S.t))) {
        const nx = nextStart(S.t, fol);
        if (nx != null) S.t = nx; else setPlaying(false);       // nothing later on any followed camera
      }
      if (S.t >= S.win.end) { S.t = S.win.end; setPlaying(false); }
      // keep the playhead in view while zoomed
      const span = S.view.end - S.view.start;
      if (S.t > S.view.end - span * 0.05 && S.view.end < S.win.end) { S.view.start = Math.min(S.t - span * 0.2, S.win.end - span); S.view.end = S.view.start + span; drawClips(); }
      render(false);
      writeHash();
    }
    requestAnimationFrame(frame);
  }
  function setPlaying(p) {
    S.playing = p;
    if (p && S.t >= S.win.end - 500) S.t = S.win.start;
    render(true);
  }
  function seek(t) {
    S.t = clamp(t, S.win.start, S.win.end);
    render(true); writeHash();
  }

  // ---------- timeline interaction ----------
  function tAtX(clientX) {
    const a = $("axis").getBoundingClientRect();
    return S.view.start + ((clientX - a.left) / a.width) * (S.view.end - S.view.start);
  }
  $("lanes").addEventListener("pointerdown", (e) => {
    if (!e.target.closest(".track")) return;
    const wasPlaying = S.playing; S.playing = false;
    const move = (ev) => seek(tAtX(ev.clientX));
    move(e);
    const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); if (wasPlaying) setPlaying(true); };
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", up);
  });
  $("axis").addEventListener("pointerdown", (e) => {
    const ax = $("axis"); ax.classList.add("drag");
    const x0 = e.clientX, v0 = { ...S.view }, w = ax.getBoundingClientRect().width;
    const move = (ev) => {
      const span = v0.end - v0.start;
      let s = v0.start - ((ev.clientX - x0) / w) * span;
      s = clamp(s, S.win.start, S.win.end - span);
      S.view = { start: s, end: s + span }; drawClips(); drawPlayhead();
    };
    const up = () => { ax.classList.remove("drag"); window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", up);
  });
  $("axis").addEventListener("dblclick", () => { S.view = { ...S.win }; drawClips(); drawPlayhead(); });
  $("tl").addEventListener("wheel", (e) => {
    if (!e.target.closest(".track, .axis")) return;
    e.preventDefault();
    const at = tAtX(e.clientX), k = Math.exp(e.deltaY * 0.0015);
    let span = clamp((S.view.end - S.view.start) * k, 20e3, S.win.end - S.win.start);
    const f = (at - S.view.start) / (S.view.end - S.view.start);
    let s = clamp(at - f * span, S.win.start, S.win.end - span);
    S.view = { start: s, end: s + span }; drawClips(); drawPlayhead();
  }, { passive: false });

  // ---------- thumbnail peek on hovering a clip bar ----------
  let peekTimer = 0, peekId = null;
  const peek = $("peek");
  function hidePeek() { clearTimeout(peekTimer); peekId = null; peek.hidden = true; }
  $("lanes").addEventListener("mousemove", (e) => {
    const bar = e.target.closest(".clip");
    if (!bar) { hidePeek(); return; }
    const ev = S.evById.get(bar.dataset.id);
    if (!ev) return;
    const place = () => {
      const w = peek.offsetWidth || 240, h = peek.offsetHeight || 170;
      peek.style.left = clamp(e.clientX - w / 2, 4, innerWidth - w - 4) + "px";
      peek.style.top = Math.max(4, e.clientY - h - 14) + "px";
    };
    if (peekId === ev.id) { place(); return; }
    clearTimeout(peekTimer);
    peekId = ev.id;
    peekTimer = setTimeout(() => {
      const cam = (S.cams.find((c) => c.id === ev.cam) || {}).name || "";
      peek.innerHTML = (ev.thumb ? `<img alt="" src="api/thumb?id=${ev.id}">` : `<div class="noimg">No thumbnail</div>`) +
        `<div class="pk"><b>${esc(cam)}</b> ${fmtT(ev.start)} · ${fmtDur((ev.end - ev.start) / 1000)}${ev.person ? " · person" : ""}</div>`;
      const img = peek.querySelector("img");
      if (img) { img.onload = place; img.onerror = () => { img.replaceWith(Object.assign(document.createElement("div"), { className: "noimg", textContent: "Thumbnail unavailable" })); place(); }; }
      peek.hidden = false; place();
    }, 120);
  });
  $("lanes").addEventListener("mouseleave", hidePeek);
  $("lanes").addEventListener("pointerdown", hidePeek);

  // ---------- controls ----------
  $("play").onclick = () => setPlaying(!S.playing);
  $("back").onclick = () => seek(S.t - 10000);
  $("fwd").onclick = () => seek(S.t + 10000);
  $("nextEv").onclick = () => { const n = nextStart(S.t, followed()); if (n != null) seek(n); };
  $("prevEv").onclick = () => { const p = prevStart(S.t, followed()); if (p != null) seek(p); };
  $("speed").onchange = (e) => { S.speed = +e.target.value; render(true); };
  $("winSpan").onchange = (e) => { S.span = +e.target.value; loadWindow(true); writeHash(); };
  $("winNow").onclick = () => { S.live = true; loadWindow(false); writeHash(); };
  $("winPrev").onclick = () => { S.live = false; S.win.end -= S.span * 60000; loadWindow(false); writeHash(); };
  $("winNext").onclick = () => {
    const e = S.win.end + S.span * 60000;
    if (e >= Date.now() - 60000) S.live = true; else { S.live = false; S.win.end = e; }
    loadWindow(false); writeHash();
  };
  $("winEnd").onchange = (e) => {
    const ms = new Date(e.target.value).getTime();
    if (!isNaN(ms)) { S.live = ms >= Date.now() - 60000; S.win.end = Math.min(ms, Date.now()); loadWindow(false); writeHash(); }
  };
  $("reload").onclick = () => loadWindow(true);
  $("camAll").onclick = () => { S.sel = new Set(S.cams.map((c) => c.id)); buildCamButtons(); buildLayout(); render(true); writeHash(); };
  $("camNone").onclick = () => { S.sel = new Set(); buildCamButtons(); buildLayout(); render(true); writeHash(); };
  $("activeOnly").onchange = () => {
    localStorage.setItem("ringHideIdle", $("activeOnly").checked ? "1" : "0");
    buildCamButtons(); buildLayout(); render(true);
  };
  window.addEventListener("resize", () => { drawAxis(); drawPlayhead(); });
  // the grid gets whatever height the timeline leaves, so refit whenever that changes (lanes added, resize)
  new ResizeObserver(() => fitGrid()).observe($("grid"));
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input, select, textarea")) return;
    if (e.key === " ") { e.preventDefault(); setPlaying(!S.playing); }
    else if (e.key === "ArrowLeft") seek(S.t - (e.shiftKey ? 30000 : 5000));
    else if (e.key === "ArrowRight") seek(S.t + (e.shiftKey ? 30000 : 5000));
    else if (e.key === "[") $("prevEv").click();
    else if (e.key === "]") $("nextEv").click();
    else if (e.key === "Escape" && S.focus) { S.focus = null; buildLayout(); render(true); }
  });

  // live window: pick up new clips once a minute (only when the window ends "now")
  setInterval(() => { if (S.live && !S.loading && !document.hidden) loadWindow(true); }, 60000);

  // ---------- status lamp ----------
  function setLamp(cls, text) { const l = $("lamp"); l.className = "lamp " + cls; l.lastChild.textContent = text; }
  async function status(first) {
    try {
      const j = await getJSON("api/status");
      if (first) {
        RigApps.render(j.apps || [], "Ring");
        if (j.demo) { document.querySelector(".rig-brand small").textContent = "timeline · demo data"; document.title = "Ring timeline (demo)"; }
      }
      if (j.login_needed) setLamp("err", "Login needed");
      else if (j.last_error_at && (!j.last_ok || j.last_error_at > j.last_ok)) setLamp("warn", "Ring error");
      else setLamp("ok", "Ring");
      $("lamp").title = j.last_error ? `Last error: ${j.last_error}` : `${j.cameras} cameras · v${j.version}`;
    } catch (e) { setLamp("err", "Offline"); }
  }
  setInterval(() => status(false), 30000);

  // ---------- start ----------
  readHash();
  $("winSpan").value = String(S.span);
  if (localStorage.getItem("ringHideIdle") === "0") $("activeOnly").checked = false;
  status(true);
  loadWindow(!!S.t);
  requestAnimationFrame(frame);
})();
