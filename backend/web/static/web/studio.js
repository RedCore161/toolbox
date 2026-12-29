"use strict";
// Audio studio: split songs into stems on the server (Demucs), mix and inspect them in the browser (Web Audio).
// Uses the helpers from app.js ($, $$, api, postForm, setMsg, storage, serviceState).

const STEM_ORDER = ["vocals", "drums", "bass", "other", "guitar", "piano"];
const MODEL_INFO = {
  htdemucs: "4 stems: vocals, drums, bass, other",
  htdemucs_6s: "6 stems: + guitar, piano",
  htdemucs_ft: "4 stems, fine-tuned (4× slower)",
  hdemucs_mmi: "4 stems, Hybrid Demucs v3",
  mdx_extra: "4 stems, MDX",
};
const TRACK_H = 104; // keep in sync with .track-head / .lane in app.css
const RULER_H = 28;
const BUCKET = 256; // samples per precomputed min/max peak
const MAX_PPS = 4000; // pixels per second at the deepest zoom
const SPEC = { fft: 2048, rows: 160, maxFrames: 8192, fmin: 30, rangeDb: 80 };

const studio = {
  ctx: null,
  master: null,
  analyser: null,
  tracks: [],
  nextId: 1,
  nextClipId: 1,
  sources: [], // scheduled { src, track, end } while playing
  scheduler: null, // interval that keeps loop iterations scheduled ahead
  nextLoopAt: 0, // ctx time at which the next loop iteration starts
  clipSel: null, // { track, clip }: the clip clicked in move mode
  moveMode: false,
  undo: [],
  redo: [],
  playing: false,
  startedAt: 0, // ctx time at which playback (re)started
  offset: 0, // song position at startedAt; the position while paused
  loop: { on: false, start: 0, end: 0 },
  pps: 40,
  fitted: false,
  jobs: [],
  recentLoaded: false,
  overviewCache: null,
  drawQueued: false,
  el: {
    msg: $("#audio-msg"),
    body: $("#studio-body"),
    empty: $("#studio-empty"),
    heads: $("#track-heads"),
    lanes: $("#lanes"),
    inner: $("#lanes-inner"),
    ruler: $("#ruler"),
    overview: $("#overview"),
    keys: $("#studio-keys"),
    playhead: $("#playhead"),
    loopRegion: $("#loop-region"),
    snapLine: $("#snap-line"),
    moveBtn: $("#tr-move"),
    play: $("#tr-play"),
    stop: $("#tr-stop"),
    loopBtn: $("#tr-loop"),
    time: $("#tr-time"),
    level: $("#tr-level"),
    exportBtn: $("#tr-export"),
    voiceMsgBtn: $("#tr-voicemsg"),
    model: $("#stem-model"),
    recent: $("#audio-recent"),
    voiceSource: $("#voice-source"),
    voiceTarget: $("#voice-target"),
    voiceConvert: $("#voice-convert"),
  },
  voiceBusy: false,
};

// ───────────── helpers ─────────────

function clock(t, decimals = 1) {
  t = Math.max(0, t);
  const m = Math.floor(t / 60);
  const s = (t - m * 60).toFixed(decimals);
  return `${m}:${s.padStart(decimals ? decimals + 3 : 2, "0")}`;
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function hexRgb(hex) {
  const n = parseInt(hex.replace("#", ""), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

const gainDb = (g) => {
  if (g <= 0) return "−∞ dB";
  const db = 20 * Math.log10(g);
  return `${db > 0.05 ? "+" : ""}${db.toFixed(1)} dB`;
};
const capitalize = (s) => s.charAt(0).toUpperCase() + s.slice(1);

function ensureContext() {
  if (studio.ctx) return studio.ctx;
  // Stems come at 44.1 kHz; using that rate avoids resampling every buffer.
  try {
    studio.ctx = new AudioContext({ sampleRate: 44100 });
  } catch {
    studio.ctx = new AudioContext();
  }
  studio.master = studio.ctx.createGain();
  studio.analyser = studio.ctx.createAnalyser();
  studio.analyser.fftSize = 1024;
  studio.master.connect(studio.analyser).connect(studio.ctx.destination);
  studio.master.gain.value = Number($("#tr-master").value);
  return studio.ctx;
}

// A track holds its decoded audio (t.buffer) and a list of clips placed on the timeline. A clip is a window into
// the buffer: { id, start (timeline s), offset (s into the buffer), length (s) }. Clips are sorted and never overlap.
// Splitting, moving and cutting only change clips, so every edit is instant, lossless and undoable.

const clipEnd = (c) => c.start + c.length;
const trackEnd = (t) => (t.clips.length ? clipEnd(t.clips[t.clips.length - 1]) : 0);
const newClip = (start, offset, length) => ({ id: studio.nextClipId++, start, offset, length });
const sortClips = (t) => t.clips.sort((a, b) => a.start - b.start);
/** The clip of `t` under timeline time `time`, if any. */
const clipAt = (t, time) => t.clips.find((c) => time >= c.start && time < clipEnd(c));

/** True when the track no longer plays its file as loaded (split, moved or cut). */
function isEdited(t) {
  if (!t.buffer) return false;
  const [c] = t.clips;
  return t.clips.length !== 1 || c.start !== 0 || c.offset !== 0 || Math.abs(c.length - t.buffer.duration) > 1e-6;
}

function duration() {
  return Math.max(0, ...studio.tracks.map(trackEnd));
}

const playable = () => studio.tracks.some((t) => t.buffer);
const audible = (t, anySolo) => !t.muted && (!anySolo || t.solo);

// ───────────── tracks ─────────────

/** kind: "file" (uploaded here), "stem" or "mix" (decoded input of a separation), "voice" (a conversion result). */
function createTrack({ name, kind, color = "--track-neutral", file = null, url, downloadName, stem = null }) {
  const ctx = ensureContext();
  const t = {
    id: studio.nextId++, name, kind, color, file, url, downloadName, stem,
    buffer: null, clips: [], peaks: null, rms: null, error: "", busy: "",
    stats: "", absent: false, separated: false,
    muted: false, solo: false, volume: 1, pan: 0, view: "wave", spec: null,
    gain: ctx.createGain(), panner: ctx.createStereoPanner(),
  };
  t.gain.connect(t.panner).connect(studio.master);
  buildTrackDom(t);
  return t;
}

function buildTrackDom(t) {
  const head = $("#track-head").content.firstElementChild.cloneNode(true);
  head.querySelector(".swatch").style.background = `var(${t.color})`;
  const nameEl = head.querySelector(".track-name");
  nameEl.textContent = t.name;
  nameEl.title = t.name;
  const btn = (act) => head.querySelector(`[data-act="${act}"]`);

  btn("mute").addEventListener("click", () => { t.muted = !t.muted; updateMix(); });
  btn("solo").addEventListener("click", () => { t.solo = !t.solo; updateMix(); });
  const volume = btn("volume");
  volume.addEventListener("input", () => setVolume(t, posToVol(Number(volume.value))));
  volume.addEventListener("dblclick", () => setVolume(t, 1));
  head.addEventListener("pointerdown", () => setActive(t));
  const pan = btn("pan");
  pan.addEventListener("input", () => { t.pan = Number(pan.value); updateMix(); });
  pan.addEventListener("dblclick", () => { pan.value = 0; t.pan = 0; updateMix(); });
  btn("separate").addEventListener("click", () => separateTrack(t));
  btn("view").addEventListener("click", () => toggleView(t));
  btn("remove").addEventListener("click", () => removeTrack(t));

  const lane = document.createElement("div");
  lane.className = "lane";
  lane.innerHTML = "<canvas></canvas>";
  t.head = head;
  t.lane = lane;
  t.canvas = lane.querySelector("canvas");
  t.canvas.addEventListener("pointerdown", laneDrag);
  t.canvas.addEventListener("pointermove", (e) => { if (!e.buttons) laneHover(e); });
  btn("download").addEventListener("click", async (e) => {
    if (!isEdited(t)) return;
    // The file behind the link is the original: download what the track plays now.
    e.preventDefault();
    downloadBlob(await editedFile(t), `${t.name.replace(/\.[^.]+$/, "")} (edited).wav`);
  });
  updateHead(t);
}

function updateHead(t) {
  const h = t.head;
  const btn = (act) => h.querySelector(`[data-act="${act}"]`);
  btn("mute").setAttribute("aria-pressed", String(t.muted));
  btn("solo").setAttribute("aria-pressed", String(t.solo));
  btn("volume").title = `Volume ${Math.round(t.volume * 100)}%, ${gainDb(t.volume)} (double-click: 100%)`;
  const val = h.querySelector(".vol-val");
  val.textContent = `${Math.round(t.volume * 100)}%`;
  const peak = outputPeak(t);
  val.classList.toggle("clip", peak > 1);
  val.title = t.buffer
    ? `Volume ${gainDb(t.volume)}; peak ${levelDb(peak)}${peak > 1 ? ": clips in the export" : ""} (↑ / ↓ on the highlighted track)`
    : "Volume (↑ / ↓ on the highlighted track)";
  const p = Math.round(t.pan * 100);
  btn("pan").title = `Pan ${p === 0 ? "center" : p < 0 ? `${-p}% L` : `${p}% R`} (double-click: center)`;
  btn("view").setAttribute("aria-pressed", String(t.view === "spec"));
  btn("view").disabled = !t.buffer;
  const sep = btn("separate");
  sep.hidden = t.kind !== "file";
  sep.disabled = Boolean(t.busy) || t.separated;
  sep.textContent = t.separated ? "Separated" : "Separate";
  const dl = btn("download");
  dl.href = t.url ?? "#";
  dl.download = t.downloadName ?? "";
  dl.hidden = !t.url;
  const edited = isEdited(t);
  dl.title = edited ? "Download the edited track (WAV)" : "Download";

  const info = h.querySelector(".track-stats");
  info.classList.toggle("error", Boolean(t.error) && !t.busy);
  if (t.busy) setMsg(info, t.busy, { busy: true });
  else if (t.error) info.textContent = t.error;
  else if (t.buffer && (edited || !t.stats)) {
    const parts = t.clips.length === 1 ? "" : ` · ${t.clips.length} parts`;
    info.textContent = `${clock(trackEnd(t))} · ${t.buffer.numberOfChannels === 1 ? "mono" : "stereo"}${parts}${edited ? " · edited" : ""}`;
  } else info.textContent = t.stats || "Loading…";
  info.title = info.textContent;
  h.classList.toggle("absent", t.absent);
}

function addTrack(t, after = null) {
  const i = after ? studio.tracks.indexOf(after) : -1;
  if (i >= 0) studio.tracks.splice(i + 1, 0, t);
  else studio.tracks.push(t);
  if (!studio.active) setActive(t);
  syncDom();
}

/** The highlighted track: the one ↑ / ↓ make louder or quieter. */
function setActive(t) {
  studio.active = t;
  for (const x of studio.tracks) {
    x.head.classList.toggle("active", x === t);
    x.lane.classList.toggle("active", x === t);
  }
  t?.head.classList.add("active");
  t?.lane.classList.add("active");
}

// Volume slider: the left half is 0–100 %, the right half 100 %–MAX_VOLUME, so quiet tracks can be raised a lot.
const MAX_VOLUME = 4; // 400 %, +12 dB
const VOLUME_STEP = 0.05;
const volToPos = (v) => (v <= 1 ? v / 2 : 0.5 + (v - 1) / (2 * (MAX_VOLUME - 1)));
const posToVol = (p) => (p <= 0.5 ? 2 * p : 1 + (p - 0.5) * 2 * (MAX_VOLUME - 1));
const levelDb = (v) => (v > 0 ? `${(20 * Math.log10(v)).toFixed(1)} dBFS` : "silent");

/** Highest absolute sample in the track's clips, from the precomputed peaks. */
function trackPeak(t) {
  if (!t.peaks) return 0;
  const perSec = t.buffer.sampleRate / BUCKET;
  let m = 0;
  for (const c of t.clips) {
    const b1 = Math.min(t.peaks.length / 2, Math.ceil((c.offset + c.length) * perSec));
    for (let b = Math.floor(c.offset * perSec); b < b1; b++) {
      m = Math.max(m, Math.abs(t.peaks[2 * b]), Math.abs(t.peaks[2 * b + 1]));
    }
  }
  return m;
}

/**
 * The track's peak as it reaches the export: volume, master and pan applied. A mono track goes through the
 * equal-power panner, which puts it at −3 dB per channel when centered; a stereo track passes the center unchanged.
 */
function outputPeak(t) {
  const x = (t.pan + 1) / 2;
  const pan = t.buffer?.numberOfChannels === 1 ? Math.max(Math.cos((x * Math.PI) / 2), Math.sin((x * Math.PI) / 2)) : 1;
  return trackPeak(t) * t.volume * Number($("#tr-master").value) * pan;
}

function setVolume(t, v) {
  t.volume = Math.min(MAX_VOLUME, Math.max(0, Math.round(v * 100) / 100));
  t.head.querySelector('[data-act="volume"]').value = volToPos(t.volume);
  updateMix();
}

function nudgeVolume(dir) {
  const t = studio.active;
  if (!t) return setMsg(studio.el.msg, "Click a track first, then use ↑ / ↓ to make it louder or quieter.", { error: true });
  setVolume(t, t.volume + dir * VOLUME_STEP);
  const peak = outputPeak(t);
  setMsg(studio.el.msg, `${t.name}: volume ${Math.round(t.volume * 100)}% (${gainDb(t.volume)})`
    + (t.buffer ? `, peak ${levelDb(peak)}` : "")
    + (peak > 1 ? ". Above 0 dBFS: it clips in the export, lower it a little." : t.volume >= MAX_VOLUME ? ". That's the maximum." : "."),
  { error: peak > 1 });
}

function removeTrack(t) {
  stopSources(t);
  if (studio.clipSel?.track === t) studio.clipSel = null;
  t.gain.disconnect();
  t.panner.disconnect();
  if (t.url?.startsWith("blob:")) URL.revokeObjectURL(t.url);
  t.head.remove();
  t.lane.remove();
  studio.tracks = studio.tracks.filter((x) => x !== t);
  if (studio.active === t) setActive(studio.tracks[0] ?? null);
  if (!playable() && studio.playing) pause();
  syncDom();
  updateMix();
}

function syncDom() {
  for (const t of studio.tracks) {
    studio.el.heads.append(t.head);
    studio.el.inner.append(t.lane);
  }
  const any = studio.tracks.length > 0;
  studio.el.body.hidden = !any;
  studio.el.overview.hidden = !any;
  studio.el.keys.hidden = !any;
  studio.el.empty.hidden = any;
  const can = playable();
  for (const b of [studio.el.play, studio.el.stop, studio.el.loopBtn, studio.el.exportBtn, studio.el.voiceMsgBtn,
    studio.el.moveBtn, $("#tr-split"), $("#tr-undo"), $("#tr-redo")]) b.disabled = !can;
  studio.el.loopBtn.disabled = !can || studio.loop.end <= studio.loop.start;
  if (can && !studio.fitted) {
    studio.fitted = true;
    requestAnimationFrame(() => setZoom(fitPps(), 0));
  }
  studio.overviewCache = null;
  refreshVoiceSelects();
  layout();
}

async function loadBuffer(t, source) {
  try {
    const data = typeof source === "string"
      ? await fetch(source).then((r) => {
        if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
        return r.arrayBuffer();
      })
      : await source.arrayBuffer();
    t.buffer = await ensureContext().decodeAudioData(data);
    t.clips = [newClip(0, 0, t.buffer.duration)];
    t.error = "";
    [t.peaks, t.rms] = computePeaks(t.buffer);
  } catch (err) {
    t.error = t.kind === "file"
      ? "The browser can't decode this file. Separate converts it on the server."
      : `Could not load: ${err.message}`;
  }
  updateHead(t);
  syncDom();
}

function addFiles(files) {
  const media = [...files].filter((f) => /^(audio|video)\//.test(f.type) || /\.(webm|mkv|mp4|m4a|mp3|wav|flac|ogg|opus|aac)$/i.test(f.name));
  if (!media.length) {
    setMsg(studio.el.msg, "Choose audio or video files.", { error: true });
    return [];
  }
  setMsg(studio.el.msg, "");
  return media.map((file) => {
    const t = createTrack({ name: file.name, kind: "file", file, url: URL.createObjectURL(file), downloadName: file.name });
    addTrack(t);
    loadBuffer(t, file);
    return t;
  });
}

// Peaks for drawing: min/max per BUCKET samples over all channels, and the mean power for the overview.
function computePeaks(buffer) {
  const n = Math.ceil(buffer.length / BUCKET);
  const peaks = new Float32Array(n * 2);
  const rms = new Float32Array(n);
  for (let b = 0; b < n; b++) { peaks[2 * b] = 1; peaks[2 * b + 1] = -1; }
  for (let c = 0; c < buffer.numberOfChannels; c++) {
    const data = buffer.getChannelData(c);
    for (let b = 0; b < n; b++) {
      let lo = peaks[2 * b], hi = peaks[2 * b + 1], sq = 0;
      const end = Math.min(data.length, (b + 1) * BUCKET);
      for (let i = b * BUCKET; i < end; i++) {
        const v = data[i];
        if (v < lo) lo = v;
        if (v > hi) hi = v;
        sq += v * v;
      }
      peaks[2 * b] = lo;
      peaks[2 * b + 1] = hi;
      rms[b] += sq / BUCKET / buffer.numberOfChannels;
    }
  }
  return [peaks, rms];
}

// ───────────── mixer & transport ─────────────

function updateMix() {
  const anySolo = studio.tracks.some((t) => t.solo);
  const now = studio.ctx?.currentTime ?? 0;
  for (const t of studio.tracks) {
    const on = audible(t, anySolo);
    t.gain.gain.setTargetAtTime(on ? t.volume : 0, now, 0.015); // short ramp: no clicks
    t.panner.pan.setTargetAtTime(t.pan, now, 0.015);
    t.lane.classList.toggle("inaudible", !on);
    t.head.classList.toggle("inaudible", !on);
    updateHead(t);
  }
  studio.overviewCache = null;
  scheduleDraw();
}

function loopActive() {
  const { on, start, end } = studio.loop;
  return on && end - start > 0.05 ? studio.loop : null;
}

function position() {
  if (!studio.playing) return studio.offset;
  let pos = studio.offset + (studio.ctx.currentTime - studio.startedAt);
  const loop = loopActive();
  if (loop && pos >= loop.end) pos = loop.start + ((pos - loop.start) % (loop.end - loop.start));
  return Math.max(0, pos);
}

/** Stops the scheduled sources (of one track, or all). */
function stopSources(track = null) {
  studio.sources = studio.sources.filter((s) => {
    if (track && s.track !== track) return true;
    try { s.src.stop(); } catch { /* never started */ }
    s.src.disconnect();
    return false;
  });
}

const CLIP_FADE = 0.003; // seconds of fade at each clip edge, so cuts and part boundaries don't click

/**
 * Schedules the parts of `t` between timeline times `from` and `to` on `ctx`, starting at ctx time `when`,
 * into `dest`. Used for playback, loop iterations and offline rendering alike. Returns the scheduled sources.
 */
function scheduleTrack(ctx, t, dest, when, from, to) {
  const out = [];
  if (!t.buffer) return out;
  for (const c of t.clips) {
    const s = Math.max(c.start, from), e = Math.min(clipEnd(c), to);
    if (e - s < 1e-4) continue;
    const src = ctx.createBufferSource();
    src.buffer = t.buffer;
    const fade = ctx.createGain();
    const t0 = when + (s - from), t1 = t0 + (e - s);
    const f = Math.min(CLIP_FADE, (e - s) / 2);
    fade.gain.setValueAtTime(0, t0);
    fade.gain.linearRampToValueAtTime(1, t0 + f);
    fade.gain.setValueAtTime(1, t1 - f);
    fade.gain.linearRampToValueAtTime(0, t1);
    src.connect(fade).connect(dest);
    src.start(t0, c.offset + (s - c.start), e - s);
    out.push({ src, track: t, end: t1 });
  }
  return out;
}

function scheduleAll(when, from, to) {
  for (const t of studio.tracks) studio.sources.push(...scheduleTrack(studio.ctx, t, t.gain, when, from, to));
}

/** While looping, keeps the next iterations scheduled about a second ahead (sample-accurate, no gaps). */
function scheduleLoopAhead() {
  const loop = loopActive();
  if (!studio.playing || !loop) return;
  const now = studio.ctx.currentTime;
  studio.sources = studio.sources.filter((s) => s.end > now - 0.1);
  while (studio.nextLoopAt < now + 1.2) {
    scheduleAll(studio.nextLoopAt, loop.start, loop.end);
    studio.nextLoopAt += loop.end - loop.start;
  }
}

function play(from = studio.offset) {
  if (!playable()) return;
  const ctx = ensureContext();
  ctx.resume();
  stopSources();
  clearInterval(studio.scheduler);
  const loop = loopActive();
  if (loop && (from < loop.start || from >= loop.end)) from = loop.start;
  if (!loop && from >= duration() - 0.01) from = 0;
  const when = ctx.currentTime + 0.03;
  scheduleAll(when, from, loop ? loop.end : duration());
  studio.startedAt = when;
  studio.offset = from;
  studio.playing = true;
  if (loop) {
    studio.nextLoopAt = when + (loop.end - from);
    scheduleLoopAhead();
    studio.scheduler = setInterval(scheduleLoopAhead, 200);
  }
  studio.el.play.textContent = "❚❚";
  studio.el.play.setAttribute("aria-label", "Pause");
  requestAnimationFrame(tick);
}

/** After an edit while playing: reschedule from the current position. */
function replay() {
  if (studio.playing) play(position());
}

function pause() {
  studio.offset = position();
  studio.playing = false;
  clearInterval(studio.scheduler);
  stopSources();
  studio.el.play.textContent = "▶";
  studio.el.play.setAttribute("aria-label", "Play");
  studio.el.level.style.width = "0";
  updatePlayhead();
}

function stop() {
  pause();
  studio.offset = loopActive()?.start ?? 0;
  updatePlayhead(true);
}

function seek(t) {
  t = Math.min(Math.max(0, t), duration());
  if (studio.playing) play(t);
  else studio.offset = t;
  updatePlayhead();
}

/** The selected region (also the loop region), whether looping or not; null if nothing is selected. */
function selection() {
  const { start, end } = studio.loop;
  return end - start > 0.05 ? studio.loop : null;
}

function setLoop(start, end, on = true) {
  const wasOn = Boolean(loopActive());
  studio.loop = { on, start: Math.max(0, start), end: Math.max(0, Math.min(end, duration())) };
  studio.el.loopBtn.setAttribute("aria-pressed", String(on));
  studio.el.loopBtn.disabled = !playable() || studio.loop.end <= studio.loop.start;
  layoutLoop();
  if (studio.playing && (wasOn || loopActive())) play(position());
}

const clearSelection = () => setLoop(0, 0, false);

const meterData = new Uint8Array(1024);
function tick() {
  if (!studio.playing) return;
  const pos = position();
  if (!loopActive() && pos >= duration()) {
    pause();
    studio.offset = duration();
    updatePlayhead();
    return;
  }
  updatePlayhead(true);
  studio.analyser.getByteTimeDomainData(meterData);
  const peak = meterData.reduce((m, v) => Math.max(m, Math.abs(v - 128)), 0) / 128;
  studio.el.level.style.width = `${Math.min(100, peak * 100)}%`;
  studio.el.level.classList.toggle("clip", peak >= 0.99);
  requestAnimationFrame(tick);
}

/** Moves the playhead; with `follow`, pages the view so the playhead stays visible. */
function updatePlayhead(follow = false) {
  const pos = position();
  const x = pos * studio.pps;
  studio.el.playhead.style.transform = `translateX(${x}px)`;
  studio.el.time.textContent = `${clock(pos)} / ${clock(duration())}`;
  const lanes = studio.el.lanes;
  if (follow && (x < lanes.scrollLeft || x > lanes.scrollLeft + lanes.clientWidth - 20)) {
    lanes.scrollLeft = Math.max(0, x - 40);
  }
  drawOverviewViewport();
}

// ───────────── layout & zoom ─────────────

function fitPps() {
  const d = duration();
  return d ? Math.max(1e-3, (studio.el.lanes.clientWidth - 2) / d) : 40;
}

function setZoom(pps, anchorX = studio.el.lanes.clientWidth / 2) {
  const lanes = studio.el.lanes;
  const anchorT = (lanes.scrollLeft + anchorX) / studio.pps;
  studio.pps = Math.min(MAX_PPS, Math.max(fitPps(), pps));
  layout();
  lanes.scrollLeft = anchorT * studio.pps - anchorX;
}

function layout() {
  const width = Math.max(studio.el.lanes.clientWidth, Math.ceil(duration() * studio.pps));
  studio.el.inner.style.width = `${width}px`;
  layoutLoop();
  updatePlayhead();
  scheduleDraw();
}

function layoutLoop() {
  const r = studio.el.loopRegion;
  const { on, start, end } = studio.loop;
  r.hidden = end - start <= 0;
  r.classList.toggle("off", !on);
  r.style.left = `${start * studio.pps}px`;
  r.style.width = `${(end - start) * studio.pps}px`;
  const sel = selection();
  studio.el.exportBtn.textContent = sel ? "Export selection" : "Export mix";
  studio.el.exportBtn.title = sel
    ? `Render the audible tracks from ${clock(sel.start)} to ${clock(sel.end)} to a WAV file (Esc clears the selection)`
    : "Render the audible tracks (mute, solo, volume, pan) to a WAV file. Drag on the waveforms to export only a part.";
  drawOverviewViewport();
}

function timeAt(clientX) {
  const rect = studio.el.lanes.getBoundingClientRect();
  return (clientX - rect.left + studio.el.lanes.scrollLeft) / studio.pps;
}

// ───────────── drawing ─────────────

function scheduleDraw() {
  if (studio.drawQueued) return;
  studio.drawQueued = true;
  requestAnimationFrame(() => {
    studio.drawQueued = false;
    if (studio.el.body.hidden || !studio.el.lanes.clientWidth) return;
    drawRuler();
    studio.tracks.forEach(drawLane);
    drawOverview();
  });
}

function sizeCanvas(canvas, width, height) {
  const dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
  }
  const g = canvas.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, width, height);
  return g;
}

function tickStep(pps) {
  const steps = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600];
  return steps.find((s) => s * pps >= 64) ?? 1200;
}

function drawRuler() {
  const w = studio.el.lanes.clientWidth;
  const g = sizeCanvas(studio.el.ruler, w, RULER_H);
  const start = studio.el.lanes.scrollLeft / studio.pps;
  const step = tickStep(studio.pps);
  g.strokeStyle = cssVar("--axis");
  g.fillStyle = cssVar("--muted");
  g.font = "11px system-ui, sans-serif";
  g.beginPath();
  g.moveTo(0, RULER_H - 0.5);
  g.lineTo(w, RULER_H - 0.5);
  for (let t = Math.floor(start / step) * step; t <= start + w / studio.pps; t += step) {
    const x = Math.round((t - start) * studio.pps) + 0.5;
    g.moveTo(x, RULER_H - 8);
    g.lineTo(x, RULER_H);
    const half = x + (step * studio.pps) / 2;
    g.moveTo(half, RULER_H - 4);
    g.lineTo(half, RULER_H);
    const label = step < 1 ? clock(t, step < 0.1 ? 2 : 1) : clock(Math.round(t), 0);
    g.fillText(label, x + 3, 12);
  }
  g.stroke();
}

function drawLane(t) {
  const w = studio.el.lanes.clientWidth;
  const h = TRACK_H - 1;
  const g = sizeCanvas(t.canvas, w, h);
  if (!t.buffer) {
    g.fillStyle = cssVar("--muted");
    g.font = "13px system-ui, sans-serif";
    g.fillText(t.busy || t.error || "Loading…", 12, h / 2 + 4);
    return;
  }
  const start = studio.el.lanes.scrollLeft / studio.pps;
  const end = start + w / studio.pps;
  const color = cssVar(t.color);
  const accent = cssVar("--accent");
  // Show part boundaries only once a track has been edited; a single untouched clip looks like before.
  const framed = isEdited(t) || studio.moveMode;
  g.fillStyle = cssVar("--grid");
  g.fillRect(0, Math.round(h / 2), w, 1);
  for (const c of t.clips) {
    if (clipEnd(c) <= start || c.start >= end) continue;
    const x0 = (c.start - start) * studio.pps, x1 = (clipEnd(c) - start) * studio.pps;
    const selected = studio.clipSel?.clip === c;
    if (framed || selected) {
      g.save();
      g.beginPath();
      g.roundRect(x0 + 0.5, 1.5, Math.max(1, x1 - x0 - 1), h - 3, 4);
      g.globalAlpha = selected ? 0.22 : 0.1;
      g.fillStyle = selected ? accent : color;
      g.fill();
      g.globalAlpha = selected ? 1 : 0.55;
      g.lineWidth = selected ? 2 : 1;
      g.strokeStyle = selected ? accent : color;
      g.stroke();
      g.restore();
    }
    g.save();
    g.beginPath();
    g.rect(Math.max(0, x0), 0, Math.min(w, x1) - Math.max(0, x0), h);
    g.clip();
    if (t.view === "spec") drawClipSpectrogram(t, c, g, x0, x1, h);
    else drawClipWave(t, c, g, start, Math.max(0, Math.floor(x0)), Math.min(w, Math.ceil(x1)), h, color);
    g.restore();
  }
  if (t.view === "spec" && !(t.spec instanceof HTMLCanvasElement)) {
    g.fillStyle = cssVar("--muted");
    g.font = "13px system-ui, sans-serif";
    g.fillText(`Computing spectrogram… ${Math.round((t.specProgress ?? 0) * 100)}%`, 12, h / 2 + 4);
  }
}

/** Waveform of clip `c` for screen pixels [xa, xb) (view starting at timeline time `start`). */
function drawClipWave(t, c, g, start, xa, xb, h, color) {
  const sr = t.buffer.sampleRate;
  const spp = sr / studio.pps; // samples per pixel
  const mid = h / 2;
  const amp = mid - 3;
  g.fillStyle = color;
  const channels = Array.from({ length: t.buffer.numberOfChannels }, (_, ch) => t.buffer.getChannelData(ch));
  const clipFirst = Math.floor(c.offset * sr), clipLast = Math.min(t.buffer.length, Math.ceil((c.offset + c.length) * sr));
  for (let x = xa; x < xb; x++) {
    const time = start + x / studio.pps; // timeline time at this pixel
    const s0 = Math.max(clipFirst, Math.floor((c.offset + time - c.start) * sr));
    const s1 = Math.min(clipLast, Math.max(s0 + 1, Math.floor((c.offset + time - c.start) * sr + spp)));
    if (s0 >= clipLast || s1 <= s0) continue;
    let lo = 1, hi = -1;
    if (spp >= BUCKET) {
      const b1 = Math.max(Math.floor(s0 / BUCKET) + 1, Math.ceil(s1 / BUCKET));
      for (let b = Math.floor(s0 / BUCKET); b < b1; b++) {
        if (t.peaks[2 * b] < lo) lo = t.peaks[2 * b];
        if (t.peaks[2 * b + 1] > hi) hi = t.peaks[2 * b + 1];
      }
    } else {
      for (const data of channels) {
        for (let i = s0; i < s1; i++) {
          if (data[i] < lo) lo = data[i];
          if (data[i] > hi) hi = data[i];
        }
      }
    }
    if (hi < lo) continue;
    hi *= t.volume; // drawn with the track volume, so amplifying shows (and clipping is visible at the edges)
    lo *= t.volume;
    const top = mid - Math.min(1, hi) * amp;
    g.fillRect(x, top, 1, Math.max(1, (Math.min(1, hi) - Math.max(-1, lo)) * amp));
  }
}

function toggleView(t) {
  t.view = t.view === "wave" ? "spec" : "wave";
  updateHead(t);
  if (t.view === "spec" && !t.spec) computeSpectrogram(t);
  scheduleDraw();
}

/** The part of the spectrogram image that clip `c` covers, stretched to screen x0…x1. */
function drawClipSpectrogram(t, c, g, x0, x1, h) {
  if (!(t.spec instanceof HTMLCanvasElement)) return;
  const framesPerSec = t.spec.width / t.buffer.duration;
  const sx = c.offset * framesPerSec;
  // Clip the source rect at the end of the image; drawImage rejects rects outside it in some browsers.
  const sw = Math.min(c.length * framesPerSec, t.spec.width - sx);
  if (sw <= 0) return;
  g.imageSmoothingEnabled = sw < x1 - x0; // smooth when stretched, crisp when squeezed
  g.drawImage(t.spec, sx, 0, sw, SPEC.rows, x0, 0, (sw / framesPerSec) * studio.pps, h);
}

// Iterative radix-2 FFT, in place on (re, im).
function makeFft(n) {
  const bits = Math.log2(n);
  const rev = new Uint32Array(n);
  for (let i = 0; i < n; i++) {
    let r = 0;
    for (let b = 0, x = i; b < bits; b++, x >>= 1) r = (r << 1) | (x & 1);
    rev[i] = r;
  }
  const cos = new Float32Array(n / 2);
  const sin = new Float32Array(n / 2);
  for (let i = 0; i < n / 2; i++) {
    cos[i] = Math.cos((2 * Math.PI * i) / n);
    sin[i] = Math.sin((2 * Math.PI * i) / n);
  }
  return (re, im) => {
    for (let i = 0; i < n; i++) {
      const j = rev[i];
      if (j > i) {
        [re[i], re[j]] = [re[j], re[i]];
        [im[i], im[j]] = [im[j], im[i]];
      }
    }
    for (let size = 2; size <= n; size *= 2) {
      const half = size / 2;
      const step = n / size;
      for (let i = 0; i < n; i += size) {
        for (let j = 0, k = 0; j < half; j++, k += step) {
          const a = i + j, b = a + half;
          const tre = re[b] * cos[k] + im[b] * sin[k];
          const tim = im[b] * cos[k] - re[b] * sin[k];
          re[b] = re[a] - tre;
          im[b] = im[a] - tim;
          re[a] += tre;
          im[a] += tim;
        }
      }
    }
  };
}

/** Log-frequency spectrogram (30 Hz … Nyquist, high frequencies on top) as an offscreen canvas, one column per frame. */
async function computeSpectrogram(t) {
  t.spec = "pending";
  const { fft: n, rows, maxFrames, fmin, rangeDb } = SPEC;
  const buffer = t.buffer;
  const hop = Math.max(512, Math.ceil(buffer.length / maxFrames));
  const frames = Math.max(1, Math.floor((buffer.length - n) / hop) + 1);
  const channels = Array.from({ length: buffer.numberOfChannels }, (_, c) => buffer.getChannelData(c));
  const fftRun = makeFft(n);
  const window = Float32Array.from({ length: n }, (_, i) => 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (n - 1)));
  const re = new Float32Array(n), im = new Float32Array(n);

  // Row r (0 = top) covers [binLo[r], binHi[r]) of the FFT, spaced logarithmically.
  const nyquist = buffer.sampleRate / 2;
  const binHz = buffer.sampleRate / n;
  const binLo = new Uint16Array(rows), binHi = new Uint16Array(rows);
  for (let r = 0; r < rows; r++) {
    const fTop = fmin * (nyquist / fmin) ** (1 - r / rows);
    const fBottom = fmin * (nyquist / fmin) ** (1 - (r + 1) / rows);
    binLo[r] = Math.min(n / 2 - 1, Math.floor(fBottom / binHz));
    binHi[r] = Math.max(binLo[r] + 1, Math.min(n / 2, Math.ceil(fTop / binHz)));
  }

  const db = new Float32Array(frames * rows);
  let maxDb = -Infinity;
  for (let f = 0; f < frames; f++) {
    const offset = f * hop;
    for (let i = 0; i < n; i++) {
      let v = 0;
      for (const data of channels) v += data[offset + i] ?? 0;
      re[i] = (v / channels.length) * window[i];
      im[i] = 0;
    }
    fftRun(re, im);
    for (let r = 0; r < rows; r++) {
      let p = 0;
      for (let k = binLo[r]; k < binHi[r]; k++) p = Math.max(p, re[k] * re[k] + im[k] * im[k]);
      const v = 10 * Math.log10(p + 1e-12);
      db[r * frames + f] = v;
      if (v > maxDb) maxDb = v;
    }
    if (f % 256 === 255) {
      t.specProgress = f / frames;
      scheduleDraw();
      await new Promise((resolve) => setTimeout(resolve));
      if (!studio.tracks.includes(t) || t.buffer !== buffer) return; // removed or cut meanwhile
    }
  }

  // One hue, light→dark: the track color over the surface, opacity by level (top rangeDb dB).
  const [cr, cg, cb] = hexRgb(cssVar(t.color));
  const canvas = Object.assign(document.createElement("canvas"), { width: frames, height: rows });
  const g = canvas.getContext("2d");
  const img = g.createImageData(frames, rows);
  for (let i = 0; i < db.length; i++) {
    const v = Math.min(1, Math.max(0, (db[i] - (maxDb - rangeDb)) / rangeDb));
    img.data[4 * i] = cr;
    img.data[4 * i + 1] = cg;
    img.data[4 * i + 2] = cb;
    img.data[4 * i + 3] = Math.round(255 * v ** 1.6);
  }
  g.putImageData(img, 0, 0);
  t.spec = canvas;
  scheduleDraw();
}

// Overview: one row per track, opacity by loudness, so you see at a glance where each stem plays.
function drawOverview() {
  const w = studio.el.body.offsetWidth - 2; // same width as the track area, minus the canvas border
  const rowH = 8;
  const h = Math.max(1, studio.tracks.length) * rowH + 4;
  if (!studio.overviewCache || studio.overviewCache.width !== w || studio.overviewCache.height !== h) {
    const cache = Object.assign(document.createElement("canvas"), { width: w, height: h });
    const g = cache.getContext("2d");
    const d = duration();
    const anySolo = studio.tracks.some((t) => t.solo);
    studio.tracks.forEach((t, row) => {
      if (!t.rms || !d) return;
      g.fillStyle = cssVar(t.color);
      const sr = t.buffer.sampleRate;
      const dim = audible(t, anySolo) ? 1 : 0.3;
      for (let x = 0; x < w; x++) {
        const time = (x / w) * d;
        const c = clipAt(t, time);
        if (!c) continue;
        const src = c.offset + time - c.start; // buffer time
        const b0 = Math.floor((src * sr) / BUCKET);
        const span = Math.min(d / w, clipEnd(c) - time);
        const b1 = Math.min(t.rms.length, Math.max(b0 + 1, Math.floor(((src + span) * sr) / BUCKET)));
        if (b0 >= t.rms.length) continue;
        let p = 0;
        for (let b = b0; b < b1; b++) p += t.rms[b];
        const level = 10 * Math.log10((p / (b1 - b0)) * t.volume * t.volume + 1e-12); // dBFS, with the track volume
        const v = Math.min(1, Math.max(0, (level + 50) / 44));
        if (v <= 0) continue;
        g.globalAlpha = v * dim;
        g.fillRect(x, 2 + row * rowH, 1, rowH - 2);
      }
    });
    studio.overviewCache = cache;
  }
  drawOverviewViewport();
}

function drawOverviewViewport() {
  const cache = studio.overviewCache;
  if (!cache) return;
  const canvas = studio.el.overview;
  const g = sizeCanvas(canvas, cache.width, cache.height);
  g.drawImage(cache, 0, 0);
  const d = duration();
  if (!d) return;
  const lanes = studio.el.lanes;
  const x0 = (lanes.scrollLeft / studio.pps / d) * cache.width;
  const x1 = ((lanes.scrollLeft + lanes.clientWidth) / studio.pps / d) * cache.width;
  g.strokeStyle = cssVar("--text");
  g.globalAlpha = 0.5;
  g.strokeRect(Math.max(0.5, x0 + 0.5), 0.5, Math.min(cache.width - 1, x1 - x0 - 1), cache.height - 1);
  g.globalAlpha = 1;
  const sel = selection();
  if (sel) {
    g.fillStyle = cssVar("--accent");
    g.globalAlpha = 0.18;
    g.fillRect((sel.start / d) * cache.width, 0, Math.max(1, ((sel.end - sel.start) / d) * cache.width), cache.height);
    g.globalAlpha = 1;
  }
  g.fillStyle = cssVar("--text");
  g.fillRect(Math.round((position() / d) * cache.width), 0, 1, cache.height);
}

// ───────────── separation ─────────────

const STEM_COLOR = (stem) => (STEM_ORDER.includes(stem) ? `--stem-${stem}` : "--track-neutral");

async function separateTrack(t) {
  const edited = isEdited(t);
  if (!(t.file || edited) || t.busy) return;
  const form = new FormData();
  form.append("audio", edited ? await editedFile(t) : t.file);
  const model = studio.el.model.value;
  if (model) form.append("model", model);

  const cold = serviceState.stems && serviceState.stems !== "running";
  const started = performance.now();
  const label = cold ? "Starting stems service…" : "Separating…";
  const update = () => {
    t.busy = `${label} ${clock((performance.now() - started) / 1000).slice(0, -2)}`;
    updateHead(t);
    if (!t.buffer) scheduleDraw();
  };
  update();
  const timer = setInterval(update, 1000);
  setMsg(studio.el.msg, "Separation runs on the server and takes about as long as the song on a CPU, seconds on a GPU.");
  try {
    const job = await postForm("/api/audio/separate/", form);
    clearInterval(timer);
    t.busy = "";
    await openJob(job, t);
    refreshRecent();
  } catch (err) {
    setMsg(studio.el.msg, `${t.name}: ${err.message}`, { error: true });
  } finally {
    clearInterval(timer);
    t.busy = "";
    updateHead(t);
    scheduleDraw();
  }
}

/** Adds the stems of a separation below `parent` (the uploaded track), or below a new "mix" track. */
async function openJob(job, parent = null) {
  if (job.kind === "voice") return openVoiceJob(job, parent);
  const urls = job.output_urls ?? {};
  const result = job.result ?? {};
  const base = job.name.replace(/\.[^.]+$/, "");
  if (parent) {
    parent.separated = true;
    parent.muted = true; // the stems take over; unmute or solo it to compare
    if (!parent.buffer && urls.mix) {
      parent.url = urls.mix;
      parent.downloadName = `${base}.flac`;
      loadBuffer(parent, urls.mix);
    }
  } else {
    parent = createTrack({ name: job.name, kind: "mix", url: urls.mix, downloadName: `${base}.flac` });
    parent.muted = true;
    addTrack(parent);
    if (urls.mix) loadBuffer(parent, urls.mix);
  }

  const stems = [...(result.stems ?? [])].sort((a, b) => STEM_ORDER.indexOf(a.name) - STEM_ORDER.indexOf(b.name));
  let after = parent;
  for (const s of stems) {
    if (!urls[s.name]) continue;
    const t = createTrack({
      name: `${capitalize(s.name)} · ${base}`, kind: "stem", stem: s.name, color: STEM_COLOR(s.name),
      url: urls[s.name], downloadName: `${base} - ${s.name}.flac`,
    });
    t.absent = !s.present;
    t.muted = !s.present; // nearly silent stems only add bleed
    t.stats = s.present
      ? `${s.rms_db.toFixed(0)} dB · active ${Math.round(s.active * 100)}% · ${Math.round(s.share * 100)}% of energy`
      : `Nothing found (active ${Math.round(s.active * 100)}%)`;
    addTrack(t, after);
    after = t;
    loadBuffer(t, urls[s.name]);
  }
  updateMix();

  const found = stems.filter((s) => s.present).map((s) => s.name);
  const missing = stems.filter((s) => !s.present).map((s) => s.name);
  setMsg(studio.el.msg,
    `${job.name}: ${found.length ? `found ${found.join(", ")}` : "no clear stems found"}`
    + (missing.length ? `; nothing in ${missing.join(", ")} (muted)` : "")
    + (result.latency_s ? `. Separated in ${result.latency_s.toFixed(0)} s on ${result.device}` : "")
    + (result.truncated ? `. Only the first ${clock(result.duration_s).slice(0, -2)} was separated.` : "."));
}

// ───────────── voice conversion ─────────────

const VOICE_ACCEPT = (t) => Boolean(t.file || t.url);

function refreshVoiceSelects() {
  const options = studio.tracks.filter(VOICE_ACCEPT);
  for (const [select, empty] of [[studio.el.voiceSource, "Choose the message…"], [studio.el.voiceTarget, "Choose the voice…"]]) {
    const current = select.value;
    select.replaceChildren(new Option(options.length ? empty : "Add a track first", ""),
      ...options.map((t) => new Option(t.name, t.id)));
    if (options.some((t) => String(t.id) === current)) select.value = current;
  }
  updateVoiceButton();
}

const voiceTrack = (select) => studio.tracks.find((t) => String(t.id) === select.value);

function updateVoiceButton() {
  const src = voiceTrack(studio.el.voiceSource), voice = voiceTrack(studio.el.voiceTarget);
  const btn = studio.el.voiceConvert;
  btn.disabled = studio.voiceBusy || !src || !voice || src === voice;
  btn.title = src && src === voice ? "Choose two different tracks" : "";
}

/** The track's audio as a File: the cut version, the original upload, or the server file of a stem / result. */
async function trackFile(t) {
  if (isEdited(t)) return editedFile(t);
  if (t.file) return t.file;
  const resp = await fetch(t.url);
  if (!resp.ok) throw new Error(`${t.name}: ${resp.status} ${resp.statusText}`);
  const blob = await resp.blob();
  return new File([blob], t.downloadName || `${t.name}.flac`, { type: blob.type });
}

async function convertVoice() {
  const src = voiceTrack(studio.el.voiceSource), voice = voiceTrack(studio.el.voiceTarget);
  if (!src || !voice || studio.voiceBusy) return;
  studio.voiceBusy = true;
  updateVoiceButton();
  const cold = serviceState.voice && serviceState.voice !== "running";
  const started = performance.now();
  const label = cold ? "Starting voice service…" : "Converting voice…";
  const update = () => {
    const s = clock((performance.now() - started) / 1000).slice(0, -2);
    src.busy = `${label} ${s}`;
    updateHead(src);
    studio.el.voiceConvert.textContent = `Converting… ${s}`;
  };
  update();
  const timer = setInterval(update, 1000);
  setMsg(studio.el.msg, "Voice conversion runs on the server: about 2 s per second of audio on a CPU.");
  try {
    const form = new FormData();
    form.append("source", await trackFile(src));
    form.append("voice", await trackFile(voice));
    const job = await postForm("/api/audio/voice/", form);
    clearInterval(timer);
    src.busy = "";
    voice.muted = true; // so Play gives the result alone
    await openVoiceJob(job, src);
    refreshRecent();
  } catch (err) {
    setMsg(studio.el.msg, `Voice conversion: ${err.message}`, { error: true });
  } finally {
    clearInterval(timer);
    src.busy = "";
    updateHead(src);
    studio.voiceBusy = false;
    studio.el.voiceConvert.textContent = "Convert voice";
    updateVoiceButton();
  }
}

/** Adds the converted message (and, muted, the voice excerpt used) below the message track. */
async function openVoiceJob(job, parent = null) {
  const urls = job.output_urls ?? {};
  const r = job.result ?? {};
  const base = job.name.replace(/\.[^.]+$/, "");
  const voiceBase = (r.voice_name ?? "voice").replace(/\.[^.]+$/, "");
  if (!parent) {
    parent = createTrack({ name: job.name, kind: "mix", url: job.source, downloadName: job.name });
    addTrack(parent);
    loadBuffer(parent, job.source);
  }
  parent.muted = true; // the converted version takes over; unmute or solo it to compare

  const sim = r.similarity ?? {};
  const converted = createTrack({
    name: `${base} · voice of ${voiceBase}`, kind: "voice", color: "--stem-vocals",
    url: urls.converted, downloadName: `${base} - voice of ${voiceBase}.flac`,
  });
  if (sim.converted_to_voice != null) {
    converted.stats = `Speaker match ${sim.converted_to_voice.toFixed(2)} (message: ${sim.message_to_voice.toFixed(2)})`;
  }
  addTrack(converted, parent);
  loadBuffer(converted, urls.converted);
  if (urls.reference) {
    const ref = createTrack({
      name: `Voice sample used · ${voiceBase}`, kind: "voice", url: urls.reference,
      downloadName: `${voiceBase} - reference.flac`,
    });
    ref.muted = true;
    ref.stats = `${r.reference_s?.toFixed(1) ?? "?"} s of speech used`;
    addTrack(ref, converted);
    loadBuffer(ref, urls.reference);
  }
  updateMix();
  setMsg(studio.el.msg,
    `${job.name}: spoken with the voice of ${r.voice_name ?? "the sample"}`
    + (r.latency_s ? ` in ${r.latency_s.toFixed(0)} s on ${r.device}` : "")
    + (sim.converted_to_voice != null
      ? `. Speaker match to the sample ${sim.converted_to_voice.toFixed(2)}, the original message ${sim.message_to_voice.toFixed(2)} (1 = same voice)`
      : "")
    + (r.truncated ? `. Only the first ${clock(r.duration_s).slice(0, -2)} was converted.` : "."));
}

for (const [select, input] of [[studio.el.voiceSource, $("#voice-source-file")], [studio.el.voiceTarget, $("#voice-target-file")]]) {
  select.addEventListener("change", updateVoiceButton);
  input.addEventListener("change", () => {
    const [t] = addFiles(input.files);
    input.value = "";
    if (t) {
      select.value = String(t.id);
      updateVoiceButton();
    }
  });
}
studio.el.voiceConvert.addEventListener("click", convertVoice);

// Record straight into a track and use it as the message or the voice sample.
const rec = { recorder: null, button: null, timer: null };

async function toggleRecording(button, select) {
  if (rec.recorder) return rec.recorder.stop();
  if (!navigator.mediaDevices?.getUserMedia) {
    return setMsg(studio.el.msg, "Recording needs a secure page: open the toolbox via http://localhost or HTTPS.", { error: true });
  }
  const mic = storage("mic"); // chosen under Speech to text
  let stream;
  try {
    // No automatic gain: it pumps and can clip. Use ↑ / ↓ on the track instead. No echo cancellation: nothing plays.
    const audio = { echoCancellation: false, autoGainControl: false, noiseSuppression: true };
    if (mic) audio.deviceId = { ideal: mic };
    stream = await navigator.mediaDevices.getUserMedia({ audio });
  } catch (err) {
    return setMsg(studio.el.msg, `Could not open the microphone: ${err.message}`, { error: true });
  }
  const [mimeType, ext] = MIME_TYPES.find(([m]) => MediaRecorder.isTypeSupported(m)) ?? ["", "webm"];
  const chunks = [];
  const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : {});
  const started = performance.now();
  recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  recorder.onstop = () => {
    stream.getTracks().forEach((t) => t.stop());
    clearInterval(rec.timer);
    Object.assign(rec, { recorder: null, button: null, timer: null });
    for (const b of $$("[data-rec]")) {
      b.disabled = false;
      b.setAttribute("aria-pressed", "false");
      b.querySelector(".label").textContent = "Record";
    }
    const blob = new Blob(chunks, { type: recorder.mimeType || mimeType });
    if (!blob.size) return setMsg(studio.el.msg, "The recording is empty.", { error: true });
    const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, "-");
    const [t] = addFiles([new File([blob], `Recording ${stamp}.${ext}`, { type: blob.type })]);
    if (t) {
      select.value = String(t.id);
      updateVoiceButton();
      setActive(t);
      setMsg(studio.el.msg, `Recorded ${clock((performance.now() - started) / 1000)}. It's a track now and selected as the `
        + `${select === studio.el.voiceSource ? "message" : "voice sample"}.`);
    }
  };
  recorder.start(250);
  Object.assign(rec, { recorder, button });
  for (const b of $$("[data-rec]")) b.disabled = b !== button;
  button.setAttribute("aria-pressed", "true");
  const label = button.querySelector(".label");
  const tick = () => { label.textContent = `Stop ${clock((performance.now() - started) / 1000, 0)}`; };
  tick();
  rec.timer = setInterval(tick, 250);
  setMsg(studio.el.msg, `Recording from ${stream.getAudioTracks()[0]?.label || "the microphone"}… Click Stop when you're done.`);
}

for (const button of $$("[data-rec]")) {
  const select = button.dataset.rec === "voice-source" ? studio.el.voiceSource : studio.el.voiceTarget;
  button.addEventListener("click", () => toggleRecording(button, select));
}
// Using the card wakes the voice service, so it is (nearly) ready by the time Convert is pressed.
$("#voice-card").addEventListener("pointerdown", () => wake("voice"), { once: true });

// ───────────── earlier results ─────────────

async function refreshRecent() {
  studio.recentLoaded = true;
  try {
    studio.jobs = await api("/api/audio-jobs/");
  } catch {
    return;
  }
  const select = studio.el.recent;
  const current = select.value;
  select.replaceChildren(new Option(studio.jobs.length ? "Choose…" : "None yet", ""), ...studio.jobs.map((j) => {
    const date = new Date(j.created_at).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });
    const what = j.kind === "voice" ? `${j.name} → voice of ${j.result?.voice_name ?? "?"}` : `${j.name} · ${j.model}`;
    return new Option(`${what} · ${date}`, j.id);
  }));
  if (studio.jobs.some((j) => String(j.id) === current)) select.value = current;
  updateRecentButtons();
}

function updateRecentButtons() {
  const none = !studio.el.recent.value;
  $("#audio-recent-load").disabled = none;
  $("#audio-recent-delete").disabled = none;
}

studio.el.recent.addEventListener("change", updateRecentButtons);
$("#audio-recent-load").addEventListener("click", () => {
  const job = studio.jobs.find((j) => String(j.id) === studio.el.recent.value);
  if (job) openJob(job);
});
$("#audio-recent-delete").addEventListener("click", async () => {
  const job = studio.jobs.find((j) => String(j.id) === studio.el.recent.value);
  if (!job || !confirm(`Delete "${job.name}" and its results from the server?`)) return;
  try {
    await api(`/api/audio-jobs/${job.id}/`, { method: "DELETE" });
    studio.el.recent.value = "";
    refreshRecent();
  } catch (err) {
    setMsg(studio.el.msg, err.message, { error: true });
  }
});

// ───────────── editing: selection, moving, splitting, cutting, undo ─────────────

const SNAP_PX = 10; // snap distance on screen
const UNDO_DEPTH = 50;

/** Scrolls the timeline while a drag is near its left or right edge. */
function autoScroll(clientX) {
  const lanes = studio.el.lanes;
  const rect = lanes.getBoundingClientRect();
  if (clientX > rect.right - 16) lanes.scrollLeft += 20;
  else if (clientX < rect.left + 16) lanes.scrollLeft -= 20;
}

/**
 * Pointer down on a waveform. In move mode a drag on a part moves it; otherwise a drag selects a time range.
 * A click seeks (and selects the part under it in move mode).
 */
function laneDrag(e) {
  if (e.button !== 0) return;
  const t = studio.tracks.find((x) => x.canvas === e.currentTarget);
  if (t) setActive(t);
  // Touch drags scroll the view; a tap only seeks.
  if (e.pointerType === "touch") return seek(timeAt(e.clientX));
  const hit = t && studio.moveMode ? clipAt(t, timeAt(e.clientX)) : null;
  if (hit) return moveClip(e, t, hit);

  const canvas = e.currentTarget;
  const t0 = Math.min(timeAt(e.clientX), duration());
  const x0 = e.clientX;
  let dragging = false;
  canvas.setPointerCapture(e.pointerId);
  const move = (ev) => {
    if (!dragging && Math.abs(ev.clientX - x0) < 4) return;
    dragging = true;
    autoScroll(ev.clientX);
    const t1 = Math.min(Math.max(0, timeAt(ev.clientX)), duration());
    studio.loop = { on: studio.loop.on, start: Math.min(t0, t1), end: Math.max(t0, t1) };
    layoutLoop();
  };
  const done = (ev) => {
    canvas.removeEventListener("pointermove", move);
    canvas.removeEventListener("pointerup", done);
    canvas.removeEventListener("pointercancel", done);
    if (ev.type === "pointercancel") return;
    if (!dragging) {
      if (studio.clipSel) {
        studio.clipSel = null;
        scheduleDraw();
      }
      if (!loopActive()) clearSelection();
      seek(t0);
      return;
    }
    setLoop(studio.loop.start, studio.loop.end, studio.loop.on);
    const sel = selection();
    if (!sel) return;
    if (!studio.playing) seek(sel.start);
    setMsg(studio.el.msg, `Selected ${clock(sel.start)} to ${clock(sel.end)} (${clock(sel.end - sel.start)}). `
      + "X cuts it out of all tracks, Export saves only this part, L loops it, Esc clears it.");
  };
  canvas.addEventListener("pointermove", move);
  canvas.addEventListener("pointerup", done);
  canvas.addEventListener("pointercancel", done);
}

/** Cursor feedback in move mode: a hand over parts. */
function laneHover(e) {
  const t = studio.tracks.find((x) => x.canvas === e.currentTarget);
  e.currentTarget.style.cursor = studio.moveMode && t && clipAt(t, timeAt(e.clientX)) ? "grab" : "";
}

function setMoveMode(on) {
  studio.moveMode = on;
  studio.el.moveBtn.setAttribute("aria-pressed", String(on));
  if (!on) studio.clipSel = null;
  for (const t of studio.tracks) t.canvas.style.cursor = "";
  scheduleDraw();
  setMsg(studio.el.msg, on
    ? "Move mode: drag parts left and right. They snap to the edges of other parts, the playhead and the selection, "
      + "and never overlap. Click a part and press Delete to remove it. M or Esc ends move mode."
    : "Move mode off.");
}

/** Drags part `c` of track `t` along the time axis. */
function moveClip(e, t, c) {
  const canvas = e.currentTarget;
  const before = snapshot();
  const grab = timeAt(e.clientX) - c.start;
  const x0 = e.clientX;
  let moved = false;
  studio.clipSel = { track: t, clip: c };
  canvas.setPointerCapture(e.pointerId);
  canvas.style.cursor = "grabbing";
  scheduleDraw();
  const move = (ev) => {
    if (!moved && Math.abs(ev.clientX - x0) < 3) return;
    moved = true;
    autoScroll(ev.clientX);
    const snapped = snapClip(t, c, timeAt(ev.clientX) - grab);
    c.start = fitClip(t, c, snapped.start);
    sortClips(t);
    const snappedHere = snapped.at != null && Math.abs(c.start - snapped.start) < 1e-9;
    showSnap(snappedHere ? snapped.at : null);
    studio.overviewCache = null;
    layout();
    setMsg(studio.el.msg, `${t.name}: part from ${clock(c.start)} to ${clock(clipEnd(c))}`
      + (snappedHere ? `, snapped to ${snapped.label}` : ""));
  };
  const done = (ev) => {
    canvas.removeEventListener("pointermove", move);
    canvas.removeEventListener("pointerup", done);
    canvas.removeEventListener("pointercancel", done);
    canvas.style.cursor = "grab";
    showSnap(null);
    if (!moved) {
      seek(timeAt(ev.clientX));
      scheduleDraw();
      setMsg(studio.el.msg, `${t.name}: part ${clock(c.start)} to ${clock(clipEnd(c))} selected. `
        + "Drag it to move it, Delete removes it, C splits the highlighted track at the playhead.");
      return;
    }
    checkpoint(before);
    afterEdit();
  };
  canvas.addEventListener("pointermove", move);
  canvas.addEventListener("pointerup", done);
  canvas.addEventListener("pointercancel", done);
}

/**
 * Snaps a part that would start at `want`: its start or end goes to a nearby part edge (on any track),
 * the timeline start, the playhead or the selection edges. Returns { start, at, label } (at = null: no snap).
 */
function snapClip(t, c, want) {
  const targets = [{ at: 0, label: "the start" }, { at: position(), label: "the playhead" }];
  const sel = selection();
  if (sel) targets.push({ at: sel.start, label: "the selection" }, { at: sel.end, label: "the selection" });
  for (const x of studio.tracks) {
    for (const o of x.clips) {
      if (o === c) continue;
      const label = x === t ? "the neighbouring part" : `a part of ${x.name}`;
      targets.push({ at: o.start, label }, { at: clipEnd(o), label });
    }
  }
  let best = { start: Math.max(0, want), at: null, label: "", d: SNAP_PX / studio.pps };
  for (const { at, label } of targets) {
    // Either the part's start or its end lands on the target.
    for (const start of [at, at - c.length]) {
      const d = Math.abs(want - start);
      if (start >= 0 && d < best.d) best = { start, at, label, d };
    }
  }
  return best;
}

/** The start closest to `want` at which part `c` fits on its track without overlapping another part. */
function fitClip(t, c, want) {
  const gaps = [];
  let edge = 0;
  for (const o of t.clips) {
    if (o === c) continue;
    gaps.push([edge, o.start]);
    edge = Math.max(edge, clipEnd(o));
  }
  gaps.push([edge, Infinity]);
  let best = null;
  for (const [a, b] of gaps) {
    if (b - a < c.length - 1e-9) continue;
    const s = Math.min(Math.max(want, a), b - c.length);
    if (best === null || Math.abs(s - want) < Math.abs(best - want)) best = s;
  }
  return best;
}

function showSnap(at) {
  const line = studio.el.snapLine;
  line.hidden = at == null;
  if (at != null) line.style.transform = `translateX(${at * studio.pps}px)`;
}

/** C: splits the highlighted track's part under the playhead in two. */
function splitAtPlayhead() {
  const t = studio.active;
  if (!t?.buffer) return setMsg(studio.el.msg, "Click a track first, then press C to split it at the playhead.", { error: true });
  const pos = position();
  const c = clipAt(t, pos);
  if (!c || pos - c.start < 0.005 || clipEnd(c) - pos < 0.005) {
    return setMsg(studio.el.msg, `${t.name} has no part under the playhead to split.`, { error: true });
  }
  checkpoint();
  const left = pos - c.start;
  t.clips.push(newClip(pos, c.offset + left, c.length - left));
  c.length = left;
  sortClips(t);
  afterEdit(pos);
  setMsg(studio.el.msg, `${t.name}: split at ${clock(pos)}. Press M and drag the parts to move them; Ctrl+Z undoes.`);
}

/** Delete: removes the part selected in move mode (leaves a gap). Returns false if none is selected. */
function deleteSelectedClip() {
  const sel = studio.clipSel;
  if (!sel || !studio.tracks.includes(sel.track) || !sel.track.clips.includes(sel.clip)) return false;
  checkpoint();
  sel.track.clips = sel.track.clips.filter((c) => c !== sel.clip);
  studio.clipSel = null;
  afterEdit();
  setMsg(studio.el.msg, `Removed a part of ${sel.track.name} (${clock(sel.clip.length)}). Ctrl+Z brings it back.`);
  return true;
}

/** X: removes the selected time range from every track and closes the gap (stems stay in sync). */
function cutSelection() {
  const sel = selection();
  if (!sel) return setMsg(studio.el.msg, "Drag on the waveforms to select a part first, then press X to cut it out.", { error: true });
  if (studio.tracks.some((t) => !t.buffer && !t.error)) return setMsg(studio.el.msg, "Wait until all tracks are loaded.", { error: true });
  const { start: a, end: b } = sel;
  if (a <= 0.001 && b >= duration() - 0.001) return setMsg(studio.el.msg, "That's everything. Select a part to cut out.", { error: true });
  const len = b - a;
  checkpoint();
  for (const t of studio.tracks) {
    const out = [];
    for (const c of t.clips) {
      const s = c.start, e = clipEnd(c);
      if (e <= a) out.push(c);
      else if (s >= b) out.push({ ...c, start: s - len });
      else {
        if (s < a) out.push({ ...c, length: a - s });
        if (e > b) out.push(newClip(a, c.offset + (b - s), e - b));
      }
    }
    t.clips = out.filter((c) => c.length > 1e-4);
  }
  studio.clipSel = null;
  clearSelection();
  afterEdit(a);
  setMsg(studio.el.msg, `Cut ${clock(len)} (${clock(a)} to ${clock(b)}) from all tracks. Ctrl+Z undoes it.`);
}

// Undo / redo keep snapshots of every track's parts: a few small objects, the audio itself is never copied.
function snapshot() {
  return {
    clips: new Map(studio.tracks.map((t) => [t, t.clips.map((c) => ({ ...c }))])),
    loop: { ...studio.loop },
    offset: position(),
  };
}

/** Call before an edit, so it can be undone. */
function checkpoint(snap = snapshot()) {
  studio.undo.push(snap);
  if (studio.undo.length > UNDO_DEPTH) studio.undo.shift();
  studio.redo = [];
}

function restore(snap) {
  for (const [t, clips] of snap.clips) {
    if (studio.tracks.includes(t)) t.clips = clips.map((c) => ({ ...c }));
  }
  studio.clipSel = null;
  studio.loop = { ...snap.loop };
  setLoop(snap.loop.start, snap.loop.end, snap.loop.on);
  afterEdit(snap.offset);
}

function undo() {
  const snap = studio.undo.pop();
  if (!snap) return setMsg(studio.el.msg, "Nothing to undo.");
  studio.redo.push(snapshot());
  restore(snap);
  setMsg(studio.el.msg, `Undone. ${studio.undo.length ? `${studio.undo.length} more step${studio.undo.length === 1 ? "" : "s"} can be undone; ` : ""}Ctrl+Shift+Z redoes.`);
}

function redo() {
  const snap = studio.redo.pop();
  if (!snap) return setMsg(studio.el.msg, "Nothing to redo.");
  studio.undo.push(snapshot());
  restore(snap);
  setMsg(studio.el.msg, "Redone.");
}

/** After parts changed: refresh the heads, timeline width and drawing, and keep playing from `pos`. */
function afterEdit(pos = position()) {
  const wasPlaying = studio.playing;
  if (wasPlaying) pause();
  studio.offset = Math.min(Math.max(0, pos), duration());
  studio.tracks.forEach(updateHead);
  studio.overviewCache = null;
  setZoom(studio.pps); // clamps the zoom to the new length
  if (wasPlaying) play(studio.offset);
}

// ───────────── export ─────────────

function encodeWav(buffer) {
  const channels = buffer.numberOfChannels, length = buffer.length, rate = buffer.sampleRate;
  const view = new DataView(new ArrayBuffer(44 + length * channels * 2));
  const text = (offset, s) => [...s].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
  text(0, "RIFF");
  view.setUint32(4, 36 + length * channels * 2, true);
  text(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, channels, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * channels * 2, true);
  view.setUint16(32, channels * 2, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, length * channels * 2, true);
  const data = Array.from({ length: channels }, (_, c) => buffer.getChannelData(c));
  let offset = 44;
  for (let i = 0; i < length; i++) {
    for (let c = 0; c < channels; c++, offset += 2) {
      const v = Math.max(-1, Math.min(1, data[c][i]));
      view.setInt16(offset, v < 0 ? v * 0x8000 : v * 0x7fff, true);
    }
  }
  return new Blob([view], { type: "audio/wav" });
}

function downloadBlob(blob, name) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

/** The track as it plays now (parts, gaps), without volume and pan, from 0 to its last part. */
async function renderTrack(t) {
  const sr = t.buffer.sampleRate;
  const end = trackEnd(t);
  const offline = new OfflineAudioContext(t.buffer.numberOfChannels, Math.max(1, Math.ceil(end * sr)), sr);
  scheduleTrack(offline, t, offline.destination, 0, 0, end);
  return offline.startRendering();
}

/** An edited track as a WAV file: for downloads and the server (separation, voice conversion). */
const editedFile = async (t) => new File([encodeWav(await renderTrack(t))],
  `${t.name.replace(/\.[^.]+$/, "")} (edited).wav`, { type: "audio/wav" });

/** Renders what you hear (the selection only, if there is one); null if nothing is audible. */
async function renderMix() {
  const sel = selection();
  const from = sel?.start ?? 0;
  const to = sel?.end ?? duration();
  const rate = ensureContext().sampleRate;
  const anySolo = studio.tracks.some((t) => t.solo);
  const tracks = studio.tracks.filter((t) => t.buffer && audible(t, anySolo) && t.volume > 0);
  if (!tracks.length || to <= from) return null;

  setMsg(studio.el.msg, "Rendering mix…", { busy: true });
  const offline = new OfflineAudioContext(2, Math.ceil((to - from) * rate), rate);
  const master = Number($("#tr-master").value);
  for (const t of tracks) {
    const gain = offline.createGain();
    gain.gain.value = t.volume * master;
    const pan = offline.createStereoPanner();
    pan.pan.value = t.pan;
    gain.connect(pan).connect(offline.destination);
    scheduleTrack(offline, t, gain, 0, from, to);
  }
  const rendered = await offline.startRendering();
  const what = `${tracks.length} track${tracks.length === 1 ? "" : "s"}, `
    + (sel ? `${clock(from)} to ${clock(to)} (${clock(to - from)})` : clock(to - from));
  return { rendered, what, sel };
}

const fileStamp = () => new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-");

async function exportMix() {
  const mix = await renderMix();
  if (!mix) return setMsg(studio.el.msg, "Nothing audible to export.", { error: true });
  downloadBlob(encodeWav(mix.rendered), `${mix.sel ? "selection" : "mix"}-${fileStamp()}.wav`);
  setMsg(studio.el.msg, `Exported ${mix.what}.`);
}

/** Renders like Export, then the server encodes it as a voice message (mono OGG/Opus). */
async function exportVoiceMessage() {
  const mix = await renderMix();
  if (!mix) return setMsg(studio.el.msg, "Nothing audible to export.", { error: true });
  setMsg(studio.el.msg, "Encoding the voice message…", { busy: true });
  const form = new FormData();
  form.append("audio", new File([encodeWav(mix.rendered)], "mix.wav", { type: "audio/wav" }));
  const resp = await fetch("/api/audio/voice-message/", { method: "POST", headers: { "X-CSRFToken": csrfToken() }, body: form });
  if (!resp.ok) {
    const data = await resp.json().catch(() => ({ detail: `${resp.status} ${resp.statusText}` }));
    throw new Error(errorText(data));
  }
  const blob = await resp.blob();
  downloadBlob(blob, `voice-message-${fileStamp()}.ogg`);
  setMsg(studio.el.msg, `Voice message saved: ${mix.what}, ${(blob.size / 1024).toFixed(0)} KB, `
    + "mono OGG/Opus (the format WhatsApp and Telegram use for voice notes).");
}

// ───────────── load from URL (yt-dlp on the server) ─────────────

function attachmentName(header) {
  const star = /filename\*=utf-8''([^;]+)/i.exec(header || "");
  if (star) { try { return decodeURIComponent(star[1]); } catch { /* fall through */ } }
  return /filename="([^"]+)"/i.exec(header || "")?.[1] || "audio";
}

async function loadUrl(url) {
  const button = $("#audio-url-load"), input = $("#audio-url");
  const started = performance.now();
  const progress = () => setMsg(studio.el.msg, `Downloading audio… ${Math.round((performance.now() - started) / 1000)} s`, { busy: true });
  progress();
  const timer = setInterval(progress, 1000);
  button.disabled = input.disabled = true;
  try {
    const resp = await fetch("/api/audio/fetch/", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
      body: JSON.stringify({ url }),
    });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({ detail: `${resp.status} ${resp.statusText}` }));
      throw new Error(errorText(data));
    }
    const blob = await resp.blob();
    const name = attachmentName(resp.headers.get("Content-Disposition"));
    clearInterval(timer);
    addFiles([new File([blob], name, { type: blob.type })]);
    setMsg(studio.el.msg, `Loaded "${name}" (${(blob.size / 1048576).toFixed(1)} MB).`);
    input.value = "";
  } catch (err) {
    setMsg(studio.el.msg, err.message, { error: true });
  } finally {
    clearInterval(timer);
    button.disabled = input.disabled = false;
  }
}

$("#audio-url-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const url = $("#audio-url").value.trim();
  if (url) loadUrl(url);
});

// ───────────── events ─────────────

const drop = $("#audio-drop");
$("#audio-files").addEventListener("change", (e) => {
  addFiles(e.target.files);
  e.target.value = "";
});
for (const target of [drop, $("#studio")]) {
  target.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  target.addEventListener("dragleave", () => drop.classList.remove("over"));
  target.addEventListener("drop", (e) => {
    e.preventDefault();
    drop.classList.remove("over");
    addFiles(e.dataTransfer.files);
  });
}

studio.el.play.addEventListener("click", () => (studio.playing ? pause() : play()));
studio.el.stop.addEventListener("click", stop);
studio.el.loopBtn.addEventListener("click", () => setLoop(studio.loop.start, studio.loop.end, !studio.loop.on));
studio.el.moveBtn.addEventListener("click", () => setMoveMode(!studio.moveMode));
$("#tr-split").addEventListener("click", splitAtPlayhead);
$("#tr-undo").addEventListener("click", undo);
$("#tr-redo").addEventListener("click", redo);
studio.el.exportBtn.addEventListener("click", () => exportMix().catch((err) => setMsg(studio.el.msg, err.message, { error: true })));
studio.el.voiceMsgBtn.addEventListener("click", async () => {
  studio.el.voiceMsgBtn.disabled = true;
  try {
    await exportVoiceMessage();
  } catch (err) {
    setMsg(studio.el.msg, `Voice message: ${err.message}`, { error: true });
  } finally {
    studio.el.voiceMsgBtn.disabled = !playable();
  }
});
$("#tr-master").addEventListener("input", (e) => {
  ensureContext();
  studio.master.gain.setTargetAtTime(Number(e.target.value), studio.ctx.currentTime, 0.015);
  e.target.title = `Master ${gainDb(Number(e.target.value))}`;
  studio.tracks.forEach(updateHead); // clip warnings include the master volume
});
$("#tr-zoom-in").addEventListener("click", () => setZoom(studio.pps * 2));
$("#tr-zoom-out").addEventListener("click", () => setZoom(studio.pps / 2));
$("#tr-zoom-fit").addEventListener("click", () => setZoom(fitPps(), 0));

studio.el.lanes.addEventListener("scroll", () => { updatePlayhead(); scheduleDraw(); });
studio.el.lanes.addEventListener("wheel", (e) => {
  if (!e.ctrlKey && !e.metaKey) return; // plain wheel scrolls; Shift + wheel scrolls sideways
  e.preventDefault();
  const rect = studio.el.lanes.getBoundingClientRect();
  setZoom(studio.pps * Math.exp(-e.deltaY * 0.002), e.clientX - rect.left);
}, { passive: false });

// Ruler: click seeks, drag selects the loop region.
studio.el.ruler.addEventListener("pointerdown", (e) => {
  const t0 = timeAt(e.clientX);
  const x0 = e.clientX;
  let dragging = false;
  studio.el.ruler.setPointerCapture(e.pointerId);
  const move = (ev) => {
    if (!dragging && Math.abs(ev.clientX - x0) < 4) return;
    dragging = true;
    const t1 = timeAt(ev.clientX);
    studio.loop = { on: studio.loop.on, start: Math.max(0, Math.min(t0, t1)), end: Math.min(duration(), Math.max(t0, t1)) };
    layoutLoop();
  };
  const up = () => {
    studio.el.ruler.removeEventListener("pointermove", move);
    studio.el.ruler.removeEventListener("pointerup", up);
    if (dragging) setLoop(studio.loop.start, studio.loop.end, true);
    else seek(t0);
  };
  studio.el.ruler.addEventListener("pointermove", move);
  studio.el.ruler.addEventListener("pointerup", up);
});

studio.el.overview.addEventListener("pointerdown", (e) => {
  const rect = studio.el.overview.getBoundingClientRect();
  const t = ((e.clientX - rect.left) / rect.width) * duration();
  studio.el.lanes.scrollLeft = t * studio.pps - studio.el.lanes.clientWidth / 2;
  seek(t);
});

document.addEventListener("keydown", (e) => {
  if ($("#tab-audio").hidden || !playable() || e.altKey) return;
  const el = e.target;
  if (el.closest?.("select, textarea, dialog") || (el.tagName === "INPUT" && el.type !== "range")) return;
  const key = e.key.toLowerCase();
  if (e.ctrlKey || e.metaKey) {
    if (key === "z" && !e.shiftKey && studio.undo.length) {
      e.preventDefault();
      undo();
    } else if (((key === "z" && e.shiftKey) || key === "y") && studio.redo.length) {
      e.preventDefault();
      redo();
    }
    return;
  }
  if (key === "x") {
    e.preventDefault();
    cutSelection();
  } else if (e.key === "Delete" || e.key === "Backspace") {
    e.preventDefault();
    if (!deleteSelectedClip()) cutSelection();
  } else if (key === "m") {
    e.preventDefault();
    setMoveMode(!studio.moveMode);
  } else if (key === "c") {
    e.preventDefault();
    splitAtPlayhead();
  } else if (e.key === "Escape") {
    if (studio.clipSel) {
      studio.clipSel = null;
      scheduleDraw();
    } else if (selection()) clearSelection();
    else if (studio.moveMode) setMoveMode(false);
  } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
    if (el.tagName === "INPUT" && el.dataset.act !== "volume") return; // other sliders move themselves
    e.preventDefault();
    nudgeVolume(e.key === "ArrowUp" ? 1 : -1);
  } else if (el.closest?.("button, a")) {
    // Space and Home belong to the focused control.
  } else if (e.code === "Space") {
    e.preventDefault();
    studio.playing ? pause() : play();
  } else if (e.key === "Home") {
    e.preventDefault();
    stop();
  } else if (key === "l") {
    if (studio.loop.end > studio.loop.start) setLoop(studio.loop.start, studio.loop.end, !studio.loop.on);
  }
});

new ResizeObserver(() => {
  if (studio.pps < fitPps()) studio.pps = fitPps();
  studio.overviewCache = null;
  layout();
}).observe(studio.el.lanes);

// Colors follow the theme: rebuild spectrograms and overview when it flips.
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  for (const t of studio.tracks) {
    if (t.spec instanceof HTMLCanvasElement) {
      t.spec = null;
      if (t.view === "spec") computeSpectrogram(t);
    }
  }
  studio.overviewCache = null;
  scheduleDraw();
});

// Models offered by the stems service (from the health poll in app.js).
document.addEventListener("health", (e) => {
  const info = e.detail.stems;
  const select = studio.el.model;
  if (!info?.models || select.dataset.filled) return;
  select.dataset.filled = "1";
  const saved = storage("stem-model");
  select.replaceChildren(...info.models.map((m) => new Option(`${m}: ${MODEL_INFO[m] ?? "Demucs model"}`, m)));
  select.value = info.models.includes(saved) ? saved : info.default;
});
studio.el.model.addEventListener("change", () => storage("stem-model", studio.el.model.value));

// Load the list of earlier results when the tab is first shown.
function onAudioTab() {
  if (!studio.recentLoaded) refreshRecent();
  scheduleDraw();
}
document.addEventListener("tabshown", (e) => e.detail === "audio" && onAudioTab());
if (!$("#tab-audio").hidden) onAudioTab();
syncDom();
