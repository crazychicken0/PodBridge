// The music player: a bar at the bottom, shuffle / repeat, and a next-up queue.
// Loaded after index.html's own script, and uses its helpers ($, esc, api, dur) and lists
// (library, shownSongs, selected, plData, playlists).
"use strict";
window.Player = (() => {
  const KEY = "pb_player";
  const ICON = {
    play: '<path d="M8 5v14l11-7z"/>',
    pause: '<path d="M6 5h4v14H6zM14 5h4v14h-4z"/>',
    prev: '<path d="M6 5h2.5v14H6zM19 5v14l-9.5-7z"/>',
    next: '<path d="M15.5 5H18v14h-2.5zM5 5l9.5 7L5 19z"/>',
    shuffle: '<path d="M14.8 4 20 4v5.2l-1.9-1.9-12 12-1.8-1.8 12-12zM4.3 6.1l1.8-1.8 4.6 4.6-1.8 1.8zM15 13.4l3.1 3.3L20 14.8V20h-5.2l1.9-1.9-3.5-3 1.8-1.7z"/>',
    repeat: '<path d="M7 7h10v3l4-4-4-4v3H5v6h2zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2z"/>',
    one: '<path d="M7 7h10v3l4-4-4-4v3H5v6h2zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2z"/><path d="M13 15V9h-1l-2 1v1h1.5v4z"/>',
    queue: '<path d="M3 6h13v2H3zM3 11h13v2H3zM3 16h9v2H3zM17 13v8l5-4z"/>',
    vol: '<path d="M3 9v6h4l5 5V4L7 9zm13.5 3A4.5 4.5 0 0 0 14 8v8a4.5 4.5 0 0 0 2.5-4zM14 3.2v2.1a7 7 0 0 1 0 13.4v2.1a9 9 0 0 0 0-17.6z"/>',
    mute: '<path d="M3 9v6h4l5 5V4L7 9zm18.6.8-1.4-1.4-2.2 2.2-2.2-2.2-1.4 1.4 2.2 2.2-2.2 2.2 1.4 1.4 2.2-2.2 2.2 2.2 1.4-1.4-2.2-2.2z"/>',
  };
  const svg = n => `<svg viewBox="0 0 24 24" aria-hidden="true">${ICON[n]}</svg>`;

  // ---- state ---------------------------------------------------------------
  // ctx: the list being played (in its own order); order: indices into ctx.tracks (shuffled or not);
  // pos: where in `order` we are; manual: songs the user queued, which play before the list goes on.
  let ctx = { name: "", tracks: [] }, order = [], pos = -1;
  let manual = [], current = null, queued = false;   // queued: `current` came from `manual`
  let history = [];                                  // {item, pos, queued}
  let shuffle = false, repeat = "off";               // off | all | one
  let volume = 0.8, muted = false;
  let failures = 0, resumeAt = 0, triedTranscode = false, saveTimer = null, seeking = false;
  const audio = new Audio();
  audio.preload = "metadata";

  const item = t => ({ path: t.path, title: t.title, artist: t.artist || "", album: t.album || "",
    has_cover: !!t.has_cover, duration_ms: t.duration_ms || 0 });
  const coverUrl = t => `/api/cover?path=${encodeURIComponent(t.path)}&v=${coverBust}`;
  const art = t => t && t.has_cover ? `<img loading="lazy" src="${coverUrl(t)}" alt="">` : `<span class="pb-noart">♪</span>`;
  const audioUrl = (t, transcode) => `/api/audio?path=${encodeURIComponent(t.path)}${transcode ? "&transcode=true" : ""}`;
  const clock = s => dur((s || 0) * 1000);

  function shuffled(a) {
    for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; }
    return a;
  }
  function makeOrder(start) {
    const all = ctx.tracks.map((_, i) => i);
    if (!shuffle) { order = all; pos = start; return; }
    order = [start, ...shuffled(all.filter(i => i !== start))];
    pos = 0;
  }

  // ---- DOM -----------------------------------------------------------------
  const bar = document.createElement("div");
  bar.id = "pbBar";
  bar.hidden = true;
  bar.innerHTML = `
    <div class="pb-now">
      <button class="pb-art" id="pbArt" title="Song details"></button>
      <div class="pb-meta"><div id="pbTitle"></div><div id="pbArtist"></div></div>
    </div>
    <div class="pb-mid">
      <div class="pb-ctl">
        <button class="pb-ic" id="pbShuffle">${svg("shuffle")}</button>
        <button class="pb-ic" id="pbPrev" title="Previous (Ctrl+←)">${svg("prev")}</button>
        <button class="pb-play" id="pbPlay" title="Play / pause (Space)">${svg("play")}</button>
        <button class="pb-ic" id="pbNext" title="Next (Ctrl+→)">${svg("next")}</button>
        <button class="pb-ic" id="pbRepeat">${svg("repeat")}</button>
      </div>
      <div class="pb-seek">
        <span id="pbAt">0:00</span><input type="range" id="pbSeek" min="0" max="1000" value="0" aria-label="Position"><span id="pbLen">0:00</span>
      </div>
    </div>
    <div class="pb-right">
      <button class="pb-ic" id="pbQueueBtn" title="Queue">${svg("queue")}</button>
      <button class="pb-ic" id="pbMute" title="Mute">${svg("vol")}</button>
      <input type="range" id="pbVol" min="0" max="100" aria-label="Volume">
    </div>`;
  const panel = document.createElement("aside");
  panel.id = "pbQueue";
  panel.hidden = true;
  const menu = document.createElement("div");
  menu.id = "pbMenu";
  menu.hidden = true;
  const toastEl = document.createElement("div");
  toastEl.id = "pbToast";
  toastEl.hidden = true;
  document.body.append(panel, bar, menu, toastEl);

  let toastTimer = null;
  function toast(msg) {
    toastEl.textContent = msg; toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.hidden = true, 2500);
  }

  // ---- rendering -----------------------------------------------------------
  function paintRange(el) {
    const p = (el.value - el.min) / (el.max - el.min) * 100;
    el.style.setProperty("--p", p + "%");
  }
  function setVisible() {
    const on = !!current;
    bar.hidden = !on;
    document.body.classList.toggle("pb-on", on);
    if (!on) panel.hidden = true;
  }
  function renderButtons() {
    const playing = !audio.paused;
    $("#pbPlay").innerHTML = svg(playing ? "pause" : "play");
    $("#pbShuffle").classList.toggle("on", shuffle);
    $("#pbShuffle").title = shuffle ? "Shuffle: on" : "Shuffle: off";
    const r = $("#pbRepeat");
    r.innerHTML = svg(repeat === "one" ? "one" : "repeat");
    r.classList.toggle("on", repeat !== "off");
    r.title = repeat === "off" ? "Repeat: off" : repeat === "all" ? "Repeat: all" : "Repeat: this song";
    $("#pbMute").innerHTML = svg(muted || !volume ? "mute" : "vol");
    $("#pbQueueBtn").classList.toggle("on", !panel.hidden);
    mark();
  }
  function renderNow() {
    setVisible();
    if (!current) return;
    $("#pbArt").innerHTML = art(current);
    $("#pbTitle").textContent = current.title;
    $("#pbTitle").title = current.title;
    $("#pbArtist").textContent = current.artist;
    renderTime();
  }
  function renderTime() {
    const len = isFinite(audio.duration) && audio.duration ? audio.duration : (current?.duration_ms || 0) / 1000;
    const at = audio.getAttribute("src") && audio.readyState ? audio.currentTime : resumeAt;
    $("#pbLen").textContent = clock(len);
    if (seeking) return;
    $("#pbAt").textContent = clock(Math.floor(at));
    const s = $("#pbSeek");
    s.value = len ? Math.round(at / len * 1000) : 0;
    paintRange(s);
  }

  const upcoming = () => order.slice(pos + 1, pos + 101).map(i => ctx.tracks[i]);
  const qRow = (t, sec, i) => `
    <div class="pb-row${sec === "now" ? " now" : ""}" ${sec === "now" ? "" : `draggable="true" data-sec="${sec}" data-i="${i}"`}>
      <div class="pb-thumb">${art(t)}</div>
      <div class="pb-t"><div>${esc(t.title)}</div><div>${esc(t.artist)}</div></div>
      <span class="pb-len">${t.duration_ms ? dur(t.duration_ms) : ""}</span>
      ${sec === "now" ? "" : `<button class="pb-x" data-qrm title="Remove from queue">✕</button>`}
    </div>`;
  function renderQueue() {
    if (panel.hidden || !current) return;
    const up = upcoming(), more = Math.max(0, order.length - pos - 1 - up.length);
    const scroll = panel.scrollTop;
    panel.innerHTML = `
      <div class="pb-qhead"><h3>Queue</h3><button id="pbQClose">Close</button></div>
      <h4>Now playing</h4>${qRow(current, "now", 0)}
      <div class="pb-sec" data-drop="manual">
        <div class="pb-qsub"><h4>Next in queue</h4>${manual.length ? `<button class="linkbtn" id="pbQClear">Clear queue</button>` : ""}</div>
        ${manual.map((t, i) => qRow(t, "manual", i)).join("") || `<div class="pb-empty">Right-click a song and choose “Add to queue”.</div>`}
      </div>
      ${ctx.tracks.length ? `<div class="pb-sec" data-drop="ctx">
        <h4>Next from: ${esc(ctx.name)}</h4>
        ${up.map((t, i) => qRow(t, "ctx", i)).join("") || `<div class="pb-empty">${repeat === "all" ? "Then it starts over." : "Nothing else."}</div>`}
        ${more ? `<div class="pb-empty">…and ${more} more</div>` : ""}
      </div>` : ""}`;
    panel.scrollTop = scroll;
  }

  // the playing song's row in the song and playlist tables
  function mark() {
    const path = current?.path, playing = !audio.paused;
    document.querySelectorAll("#lib tr[data-i], #plItems tr[data-pli]").forEach(tr => {
      const t = tr.dataset.i !== undefined ? library[+tr.dataset.i] : plData?.items[+tr.dataset.pli];
      const is = !!t && t.path === path;
      tr.classList.toggle("pb-current", is);
      tr.classList.toggle("pb-playing", is && playing);
    });
  }
  function update() { renderNow(); renderButtons(); renderQueue(); save(); }

  // ---- playback ------------------------------------------------------------
  function load(autoplay, at = 0) {
    triedTranscode = false;
    resumeAt = at;
    audio.src = audioUrl(current);
    if (autoplay) audio.play().catch(() => {});
    mediaSession();
    update();
  }
  function stop() {
    audio.pause();
    audio.removeAttribute("src");
    audio.load();          // drops the connection, so the file can be moved or deleted
    current = null; pos = -1; order = []; ctx = { name: "", tracks: [] }; history = []; resumeAt = 0;
    update();
  }

  /** Play `list` starting at index `start`; "shuffle" picks a random start and turns shuffle on. */
  function playList(list, start, name) {
    const chosen = list[start];
    const tracks = list.filter(t => !t.video && !t.missing);
    if (!tracks.length) { toast("There is no song to play here"); return; }
    let i;
    if (start === "shuffle") { shuffle = true; i = Math.floor(Math.random() * tracks.length); }
    else i = Math.max(0, tracks.indexOf(chosen));
    if (current) history.push({ item: current, pos, queued, ctx });
    ctx = { name, tracks: tracks.map(item) };
    makeOrder(i);
    current = ctx.tracks[i]; queued = false; failures = 0;
    load(true);
  }

  function advance(auto = false) {
    if (!current) return;
    if (auto && repeat === "one") { audio.currentTime = 0; audio.play().catch(() => {}); return; }
    const was = { item: current, pos, queued, ctx };
    if (manual.length) { current = manual.shift(); queued = true; }
    else if (pos + 1 < order.length) { current = ctx.tracks[order[++pos]]; queued = false; }
    else if (ctx.tracks.length && (repeat === "all" || !auto)) {
      // the end of the list: start over (repeat is on, or the user pressed Next)
      if (shuffle) order = shuffled(order.slice());
      pos = 0; current = ctx.tracks[order[0]]; queued = false;
    } else { audio.pause(); audio.currentTime = 0; update(); return; }
    history.push(was);
    if (history.length > 200) history.shift();
    load(true);
  }

  function back() {
    if (!current) return;
    if (audio.currentTime > 3) { audio.currentTime = 0; return; }
    const h = history.pop();
    if (h) {
      if (queued) manual.unshift(current);
      const n = h.ctx.tracks.indexOf(h.item);
      if (h.ctx !== ctx) { ctx = h.ctx; if (ctx.tracks.length) makeOrder(n >= 0 ? n : Math.max(h.pos, 0)); else { order = []; pos = -1; } }
      else pos = !h.queued && order.indexOf(n) >= 0 ? order.indexOf(n) : h.pos;      // shuffle may have changed since
      current = h.item; queued = h.queued;
    } else if (pos > 0) { current = ctx.tracks[order[--pos]]; queued = false; }
    else { audio.currentTime = 0; return; }
    load(true);
  }

  function toggle() {
    if (!current) return;
    if (!audio.getAttribute("src")) load(true, resumeAt);
    else if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  }

  function setShuffle(on) {
    shuffle = on;
    if (ctx.tracks.length && pos >= 0) makeOrder(order[pos]);
    update();
  }

  function enqueue(list, next = false) {
    const add = list.filter(t => t && !t.video && !t.missing).map(item);
    if (!add.length) return;
    if (!current) {                 // nothing playing: start with them
      ctx = { name: "", tracks: [] }; order = []; pos = -1;
      current = add.shift(); queued = true; manual.push(...add);
      load(true);
      return;
    }
    next ? manual.unshift(...add) : manual.push(...add);
    toast(add.length === 1 ? (next ? "Playing next: " : "Added to queue: ") + add[0].title
      : `${add.length} songs ${next ? "playing next" : "added to the queue"}`);
    update();
  }

  // Songs being deleted: forget them (and let go of the file first).
  function drop(paths) {
    const gone = new Set(paths);
    manual = manual.filter(t => !gone.has(t.path));
    history = history.filter(h => !gone.has(h.item.path));
    const curPath = current?.path, wasPlaying = !audio.paused;
    const before = order.slice(0, pos + 1).filter(i => !gone.has(ctx.tracks[i].path)).length;
    const kept = order.map(i => ctx.tracks[i]).filter(t => !gone.has(t.path));
    const keptCtx = ctx.tracks.filter(t => !gone.has(t.path));
    ctx = { name: ctx.name, tracks: keptCtx };
    order = kept.map(t => keptCtx.indexOf(t));
    pos = before - 1;
    history.forEach(h => h.ctx = ctx);
    if (curPath && gone.has(curPath)) {
      audio.pause(); audio.removeAttribute("src"); audio.load();
      if (manual.length) { current = manual.shift(); queued = true; }
      else if (pos + 1 < order.length) { current = ctx.tracks[order[++pos]]; queued = false; }
      else { stop(); return; }
      load(wasPlaying);
      return;
    }
    update();
  }

  // Tags changed (edit, metadata check): show the new ones.
  function refresh(lib) {
    const byPath = new Map(lib.map(t => [t.path, t]));
    const fresh = t => { const n = byPath.get(t.path); if (n) Object.assign(t, item(n)); };
    ctx.tracks.forEach(fresh); manual.forEach(fresh);
    if (current) fresh(current);
    update();
  }

  // ---- audio events --------------------------------------------------------
  audio.addEventListener("loadedmetadata", () => { if (resumeAt) audio.currentTime = Math.min(resumeAt, audio.duration || resumeAt); resumeAt = 0; renderTime(); });
  audio.addEventListener("timeupdate", () => {
    renderTime();
    if (!saveTimer) saveTimer = setTimeout(() => { saveTimer = null; save(); }, 3000);
  });
  audio.addEventListener("durationchange", renderTime);
  audio.addEventListener("play", () => {
    document.querySelectorAll("audio, video").forEach(m => m.pause());
    renderButtons();
  });
  audio.addEventListener("playing", () => { failures = 0; });
  audio.addEventListener("pause", () => { renderButtons(); save(); });
  audio.addEventListener("ended", () => advance(true));
  audio.addEventListener("error", () => {
    if (!current || !audio.getAttribute("src")) return;
    if (!triedTranscode) {          // a format the browser can't decode (ALAC, AIFF): have PodBridge convert it
      triedTranscode = true;
      audio.src = audioUrl(current, true);
      audio.play().catch(() => {});
      return;
    }
    toast(`Can't play “${current.title}”`);
    if (++failures < 4) advance(false);
    else audio.removeAttribute("src");
  });
  // another player on the page (a video, the Geometry Dash preview) starts: pause the music
  document.addEventListener("play", e => { if (e.target !== audio) audio.pause(); }, true);

  // ---- media keys and the system's "now playing" ----------------------------
  function mediaSession() {
    if (!("mediaSession" in navigator) || !current) return;
    navigator.mediaSession.metadata = new MediaMetadata({ title: current.title, artist: current.artist, album: current.album,
      artwork: current.has_cover ? [{ src: location.origin + coverUrl(current), sizes: "512x512" }] : [] });
  }
  if ("mediaSession" in navigator) {
    const on = (a, f) => { try { navigator.mediaSession.setActionHandler(a, f); } catch {} };
    on("play", toggle); on("pause", () => audio.pause());
    on("previoustrack", back); on("nexttrack", () => advance(false));
    on("seekto", d => { audio.currentTime = d.seekTime; });
  }

  // ---- saving (a reload, or PodBridge restarting after an update, keeps the queue) ----
  function save() {
    try {
      if (!current) localStorage.removeItem(KEY);
      else localStorage.setItem(KEY, JSON.stringify({ ctx, order, pos, current, queued, manual, shuffle, repeat,
        time: audio.getAttribute("src") && audio.readyState ? audio.currentTime : resumeAt }));
      localStorage.setItem(KEY + "_prefs", JSON.stringify({ shuffle, repeat, volume, muted }));
    } catch {}
  }
  function restore() {
    try {
      const p = JSON.parse(localStorage.getItem(KEY + "_prefs") || "{}");
      shuffle = !!p.shuffle; repeat = p.repeat || "off"; volume = p.volume ?? 0.8; muted = !!p.muted;
      const s = JSON.parse(localStorage.getItem(KEY) || "null");
      if (s && s.current) ({ ctx, order, pos, current, queued, manual } = s), resumeAt = s.time || 0;
    } catch {}
    audio.volume = volume; audio.muted = muted;
    const v = $("#pbVol"); v.value = Math.round(volume * 100); paintRange(v);
    mediaSession();
    renderNow(); renderButtons();
  }
  window.addEventListener("pagehide", save);

  // ---- controls ------------------------------------------------------------
  $("#pbPlay").onclick = toggle;
  $("#pbNext").onclick = () => advance(false);
  $("#pbPrev").onclick = back;
  $("#pbShuffle").onclick = () => setShuffle(!shuffle);
  $("#pbRepeat").onclick = () => { repeat = repeat === "off" ? "all" : repeat === "all" ? "one" : "off"; update(); };
  $("#pbMute").onclick = () => { muted = !muted; audio.muted = muted; renderButtons(); save(); };
  $("#pbQueueBtn").onclick = () => { panel.hidden = !panel.hidden; renderQueue(); renderButtons(); };
  $("#pbArt").onclick = () => {
    const t = library.find(t => t.path === current?.path);
    if (t) showTrack(t); else toast("That song is in another library");
  };
  $("#pbVol").oninput = e => { volume = e.target.value / 100; muted = false; audio.volume = volume; audio.muted = false; paintRange(e.target); renderButtons(); save(); };
  $("#pbSeek").oninput = e => {
    seeking = true; paintRange(e.target);
    $("#pbAt").textContent = clock(Math.floor(e.target.value / 1000 * (audio.duration || (current.duration_ms / 1000))));
  };
  $("#pbSeek").onchange = e => {
    seeking = false;
    const at = e.target.value / 1000 * (audio.duration || current.duration_ms / 1000);
    if (audio.getAttribute("src") && audio.readyState) audio.currentTime = at; else resumeAt = at;
    renderTime();
  };

  // ---- the queue panel: click to jump, remove, drag to reorder ---------------
  function takeFrom(sec, i) {
    if (sec === "manual") return manual.splice(i, 1)[0];
    return ctx.tracks[order.splice(pos + 1 + i, 1)[0]];
  }
  panel.addEventListener("click", e => {
    if (e.target.id === "pbQClose") { panel.hidden = true; renderButtons(); return; }
    if (e.target.id === "pbQClear") { manual = []; update(); return; }
    const row = e.target.closest(".pb-row[data-sec]");
    if (!row) return;
    const sec = row.dataset.sec, i = +row.dataset.i;
    if (e.target.closest("[data-qrm]")) { takeFrom(sec, i); update(); return; }
    history.push({ item: current, pos, queued, ctx });
    if (sec === "manual") { current = manual[i]; manual.splice(0, i + 1); queued = true; }
    else { pos += 1 + i; current = ctx.tracks[order[pos]]; queued = false; }
    load(true);
  });
  let drag = null;
  panel.addEventListener("dragstart", e => {
    const row = e.target.closest(".pb-row[data-sec]");
    if (row) { drag = { sec: row.dataset.sec, i: +row.dataset.i }; e.dataTransfer.effectAllowed = "move"; }
  });
  const clearOver = () => panel.querySelectorAll(".over").forEach(x => x.classList.remove("over"));
  panel.addEventListener("dragover", e => {
    const sec = e.target.closest("[data-drop]");
    if (!drag || !sec) return;
    e.preventDefault(); clearOver();
    (e.target.closest(".pb-row") || sec).classList.add("over");
  });
  panel.addEventListener("drop", e => {
    const sec = e.target.closest("[data-drop]");
    if (!drag || !sec) return;
    e.preventDefault();
    const row = e.target.closest(".pb-row[data-sec]"), to = sec.dataset.drop;
    let at = row ? +row.dataset.i : (to === "manual" ? manual.length : 0);
    const t = takeFrom(drag.sec, drag.i);
    if (to === "manual") manual.splice(at, 0, t);
    else {
      let n = ctx.tracks.indexOf(t);
      if (n < 0) n = ctx.tracks.push(t) - 1;
      order.splice(pos + 1 + at, 0, n);
    }
    drag = null;
    update();
  });
  panel.addEventListener("dragend", () => { drag = null; clearOver(); });

  // ---- right-click / ⋯ menu on songs -----------------------------------------
  function songsFor(tr) {
    if (tr.dataset.i !== undefined) {
      const t = library[+tr.dataset.i];
      return { list: shownSongs, t, name: $("#search").value.trim() ? "Search results" : "Songs",
        many: selected.has(t.path) && selected.size > 1 ? shownSongs.filter(x => selected.has(x.path)) : null };
    }
    const t = plData.items[+tr.dataset.pli];
    return { list: plData.items, t, name: plData.name, many: null };
  }
  function openMenu(tr, x, y) {
    const { list, t, name, many } = songsFor(tr);
    if (!t || t.video || t.missing) return false;
    const pick = many || [t];
    const actions = [
      ["Play", () => playList(list, list.indexOf(t), name)],
      [many ? `Play these ${many.length} next` : "Play next", () => enqueue(pick, true)],
      [many ? `Add ${many.length} to queue` : "Add to queue", () => enqueue(pick)],
    ];
    if (tr.dataset.i !== undefined) actions.push(["Song details", () => showTrack(t)]);
    menu.innerHTML = actions.map((a, i) => `<button data-m="${i}">${esc(a[0])}</button>`).join("");
    menu.onclick = e => { const b = e.target.closest("[data-m]"); if (b) { e.stopPropagation(); menu.hidden = true; actions[+b.dataset.m][1](); } };
    menu.hidden = false;
    menu.style.left = Math.min(x, innerWidth - menu.offsetWidth - 8) + "px";
    menu.style.top = Math.min(y, innerHeight - menu.offsetHeight - 8) + "px";
    return true;
  }
  const songRow = el => el.closest("#lib tr[data-i], #plItems tr[data-pli]");
  document.addEventListener("contextmenu", e => {
    const tr = songRow(e.target);
    if (tr && openMenu(tr, e.clientX, e.clientY)) e.preventDefault();
    else menu.hidden = true;
  });
  document.addEventListener("scroll", () => menu.hidden = true, true);

  // Capture phase: runs before index.html's handlers, which would open the song's details.
  document.addEventListener("click", e => {
    if (!menu.contains(e.target)) menu.hidden = true;
    const hit = e.target.closest("[data-pbplay], [data-pbmore], [data-pbact]");
    if (!hit) return;
    e.stopPropagation();
    if (hit.dataset.pbmore !== undefined) {
      const r = hit.getBoundingClientRect();
      openMenu(songRow(hit), r.left, r.bottom + 2);
    } else if (hit.dataset.pbplay !== undefined) {
      const tr = songRow(hit), { list, t, name } = songsFor(tr);
      if (current && t.path === current.path) toggle();
      else playList(list, list.indexOf(t), name);
    } else {
      const act = hit.dataset.pbact;
      if (act === "songs") playList(shownSongs, 0, $("#search").value.trim() ? "Search results" : "Songs");
      else if (act === "songs-shuffle") playList(shownSongs, "shuffle", $("#search").value.trim() ? "Search results" : "Songs");
      else if (act === "pl") playList(plData.items, shuffle ? "shuffle" : 0, plData.name);
      else if (act === "pl-shuffle") playList(plData.items, "shuffle", plData.name);
      else if (act === "pl-queue") enqueue(plData.items);
      else if (act === "sel-next" || act === "sel-queue") {
        enqueue(library.filter(t => selected.has(t.path)), act === "sel-next");
      } else {          // the song details dialog: trk-play / trk-next / trk-queue
        const t = library.find(t => t.path === hit.dataset.path);
        if (!t) return;
        if (act === "trk-play") playList(shownSongs.includes(t) ? shownSongs : [t], Math.max(0, shownSongs.indexOf(t)), "Songs");
        else enqueue([t], act === "trk-next");
        hit.closest("dialog")?.close();
      }
    }
  }, true);

  // ---- keyboard ------------------------------------------------------------
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && !menu.hidden) { menu.hidden = true; return; }
    if (!current || e.altKey || document.querySelector("dialog[open]")) return;
    if (e.target.closest("input:not([type=range]):not([type=checkbox]), textarea, select, [contenteditable]")) return;
    const mod = e.ctrlKey || e.metaKey;
    if (e.code === "Space" && !mod) {
      if (e.target.closest("button, a, input") && !bar.contains(e.target)) return;
      e.preventDefault(); if (!e.repeat) toggle();
    } else if (mod && e.key === "ArrowRight") { e.preventDefault(); advance(false); }
    else if (mod && e.key === "ArrowLeft") { e.preventDefault(); back(); }
    else if (mod && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
      e.preventDefault();
      const v = $("#pbVol"); v.value = +v.value + (e.key === "ArrowUp" ? 5 : -5); v.oninput({ target: v });
    }
  });

  restore();
  return { mark, refresh, drop, playList, enqueue };
})();
