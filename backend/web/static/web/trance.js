"use strict";
// Trance studio: the page around the sound engine (trance-engine.js), the generators (trance-songs.js) and the voice
// effects (trance-voice.js).
// Uses the helpers from app.js ($, $$, api, setMsg, storage, csrfToken, errorText, MIME_TYPES) and downloadBlob / addFiles from studio.js.

(() => {
  const E = TranceEngine, S = TranceSongs, V = TranceVoice;
  const panel = $("#tab-trance");
  const el = (name) => $(`#tc-${name}`);
  const DEF = Object.fromEntries(E.CHANNELS.map((c) => [c.id, c]));
  const COLORS = {
    kick: "--stem-drums", clap: "--stem-drums", hat: "--stem-drums", ohat: "--stem-drums", perc: "--stem-drums",
    bass: "--stem-bass", acid: "--stem-other", lead: "--stem-vocals", arp: "--type-audio", pad: "--stem-guitar", fx: "--type-log",
    vocal: "--stem-piano",
  };
  const LETTERS = "ABCD";
  const ARROW = { 1: " ↗", "-1": " ↘", 0: "" };
  const RATE = 44100;
  const UNDO_STEPS = 60;

  const st = {
    song: null,
    savedId: null, // the track on the server that Save overwrites
    ch: "acid", sec: 0, pats: Object.fromEntries(E.CHANNELS.map((c) => [c.id, 0])),
    note: null, // selected note of the piano roll
    lastLen: 1, clip: null, brush: "select", loop: false,
    playing: false, step: 0, nowStep: -1,
    undo: [], redo: [], lastKey: null, lastAt: 0,
    audio: null, send: null, sleep: 0, worker: null, saveTimer: 0, ready: false,
  };

  const say = (text, options) => setMsg(el("msg"), text, options);
  const tell = (what) => (err) => say(`${what}: ${err.message}`, { error: true });
  const channel = () => st.song.channels[st.ch];
  const pattern = () => channel().patterns[st.pats[st.ch]];
  const section = () => st.song.sections[st.sec];
  /** First step of every section, and the length of the song as the last entry. */
  const starts = () => st.song.sections.reduce((list, s) => [...list, list[list.length - 1] + s.bars * 16], [0]);
  const node = (tag, props = {}, ...children) => {
    const n = Object.assign(document.createElement(tag), props);
    n.append(...children);
    return n;
  };
  /** Calls move(event) until the pointer is released. */
  function drag(move, done = () => {}) {
    const end = () => {
      removeEventListener("pointermove", move);
      removeEventListener("pointerup", end);
      removeEventListener("pointercancel", end);
      done();
    };
    addEventListener("pointermove", move);
    addEventListener("pointerup", end);
    addEventListener("pointercancel", end);
  }

  // ───────────── audio ─────────────

  /** Opens the audio output on first use. Without AudioWorklet (plain HTTP) the engine runs on the page's thread. */
  function openAudio() {
    st.audio ??= (async () => {
      let ctx, send;
      try { ctx = new AudioContext({ sampleRate: RATE }); } catch { ctx = new AudioContext(); }
      if (ctx.audioWorklet) {
        await ctx.audioWorklet.addModule(panel.dataset.engine);
        const worklet = new AudioWorkletNode(ctx, "trance-engine", { numberOfInputs: 0, outputChannelCount: [2] });
        worklet.port.onmessage = (e) => onStatus(e.data);
        worklet.onprocessorerror = () => {
          st.audio = st.send = null;
          setPlaying(false);
          say("The sound engine stopped. Press play to start it again.", { error: true });
        };
        worklet.connect(ctx.destination);
        send = (m) => worklet.port.postMessage(m);
        send({ type: "song", song: st.song });
      } else {
        const engine = new E.Engine(ctx.sampleRate);
        send = (m) => engine.handle(structuredClone(m));
        send({ type: "song", song: st.song });
        const script = ctx.createScriptProcessor(4096, 0, 2);
        script.onaudioprocess = ({ outputBuffer }) => {
          engine.process(outputBuffer.getChannelData(0), outputBuffer.getChannelData(1), outputBuffer.length);
          onStatus(engine.status());
        };
        script.connect(ctx.destination);
        st.script = script; // Chrome stops a script node that nothing refers to
      }
      send({ type: "samples", samples: samples() });
      send({ type: "loop", id: st.loop ? section().id : null });
      st.send = send;
      return ctx;
    })().catch((err) => { st.audio = null; throw err; });
    return st.audio;
  }
  const send = (m) => st.send?.(m);

  async function wakeAudio() {
    const ctx = await openAudio();
    clearTimeout(st.sleep);
    if (ctx.state !== "running") await ctx.resume();
  }
  /** Lets the echoes ring out, then stops computing silence. */
  function restAudio() {
    clearTimeout(st.sleep);
    st.sleep = setTimeout(async () => {
      const ctx = await st.audio;
      if (!st.playing) ctx?.suspend();
    }, 12_000);
  }

  async function play() {
    try {
      await wakeAudio();
    } catch (err) {
      tell("Could not open the audio output")(err);
      return;
    }
    send({ type: "play", step: starts()[st.sec] });
    setPlaying(true);
  }
  function stop() {
    send({ type: "stop" });
    setPlaying(false);
    restAudio();
  }
  function setPlaying(on) {
    st.playing = on;
    if (on) st.step = starts()[st.sec];
    el("play").textContent = on ? "■" : "▶";
    el("play").setAttribute("aria-label", on ? "Stop" : "Play");
    if (!on) {
      el("level").style.width = "0";
      $$("#tc-grid .tc-level i").forEach((bar) => (bar.style.width = "0"));
    }
    paintPosition();
  }
  function setLoop(on) {
    st.loop = on;
    el("loop").setAttribute("aria-pressed", String(on));
    send({ type: "loop", id: on ? section().id : null });
  }

  /** Lets you hear a note while the song is stopped. */
  async function preview(degree, len = 2) {
    if (st.playing) return;
    try {
      await wakeAudio();
      send({ type: "preview", id: st.ch, degree, len: st.ch === "vocal" ? len : Math.min(len, 4) });
      restAudio();
    } catch { /* no audio output: editing still works */ }
  }

  function onStatus(s) {
    if (s.ended && st.playing) {
      setPlaying(false);
      restAudio();
    }
    // `playing` is still false in a message that was under way when play was pressed.
    if (!st.playing || !s.playing || panel.hidden) return;
    st.step = s.step;
    el("level").style.width = `${Math.min(100, Math.max(...s.level) * 100)}%`;
    $$("#tc-grid .tc-level i").forEach((bar, i) => (bar.style.width = `${Math.min(100, Math.sqrt(s.peaks[i]) * 100)}%`));
    paintPosition();
  }

  const clockText = (steps) => {
    const t = (steps * 15) / st.song.bpm;
    return `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  };

  function paintPosition() {
    const at = starts(), total = at[at.length - 1];
    const step = st.playing ? Math.min(st.step, total - 0.01) : at[st.sec];
    const si = Math.max(0, at.findIndex((_, i) => step < at[i + 1]));
    el("time").textContent = `Bar ${Math.floor(step / 16) + 1} · ${clockText(step)} / ${clockText(total)}`;

    const line = el("playhead"), column = el("grid").children[si + 1];
    line.hidden = !st.playing;
    if (st.playing && column) {
      const x = column.offsetLeft + ((step - at[si]) / (at[si + 1] - at[si])) * column.offsetWidth;
      line.style.transform = `translateX(${x}px)`;
      // It must not run over the channel names, which stay in place when the grid scrolls.
      line.style.visibility = x - el("arrange").scrollLeft < el("grid").firstElementChild.offsetWidth ? "hidden" : "";
    }

    // In the editor: only while the pattern on show is the one that plays.
    const cell = st.playing && st.song.sections[si]?.cells[st.ch];
    const live = Boolean(cell) && cell.p === st.pats[st.ch];
    const inside = live ? (step - at[si]) % (pattern().bars * 16) : -1;
    if (DEF[st.ch].kind === "hits") {
      const now = live ? Math.floor(inside) : -1;
      if (now === st.nowStep) return;
      el("steps").children[st.nowStep]?.classList.remove("now");
      el("steps").children[now]?.classList.add("now");
      st.nowStep = now;
    } else {
      el("roll-head").hidden = !live;
      if (live) el("roll-head").style.transform = `translateX(${inside * roll.cw}px)`;
    }
  }

  // ───────────── undo and draft ─────────────

  const snapshot = () => JSON.stringify({ song: st.song, savedId: st.savedId });
  // The track in progress survives a reload, saved or not.
  const saveDraft = () => { if (st.song) storage("trance-draft", snapshot()); };
  const paintUndo = () => { el("undo").disabled = !st.undo.length; el("redo").disabled = !st.redo.length; };

  /** Remembers the state before a change. Changes with the same key in quick succession (a slider) count as one. */
  function checkpoint(key = null) {
    const now = performance.now();
    if (!key || key !== st.lastKey || now - st.lastAt > 1000) {
      st.undo.push(snapshot());
      if (st.undo.length > UNDO_STEPS) st.undo.shift();
      st.redo = [];
    }
    st.lastKey = key;
    st.lastAt = now;
    clearTimeout(st.saveTimer);
    st.saveTimer = setTimeout(saveDraft, 500);
    paintUndo();
  }

  function load(song, savedId = null) {
    st.song = song;
    st.savedId = savedId;
    st.sec = Math.min(st.sec, song.sections.length - 1);
    st.note = null;
    const cell = section().cells[st.ch];
    if (cell) st.pats[st.ch] = cell.p;
    send({ type: "song", song });
    sendSamples();
    if (st.loop) setLoop(true);
    renderGlobals();
    renderArrangement();
    renderVocals();
    renderSound();
    renderEditor();
    paintUndo();
    paintPosition();
  }
  function travel(from, to) {
    if (!from.length) return;
    to.push(snapshot());
    const { song, savedId } = JSON.parse(from.pop());
    st.lastKey = null;
    load(song, savedId);
    saveDraft();
  }
  const undo = () => travel(st.undo, st.redo);
  const redo = () => travel(st.redo, st.undo);
  /** Puts another track in place of the current one; undo brings it back. */
  function replaceSong(song, savedId = null) {
    checkpoint();
    st.sec = 0;
    load(song, savedId);
    if (st.playing) send({ type: "play", step: 0 });
  }

  function sendGlobals() {
    const { bpm, swing, key, scale, mix } = st.song;
    send({ type: "globals", song: { bpm, swing, key, scale, mix } });
  }
  const sendSections = () => send({ type: "sections", sections: st.song.sections });
  const sendPattern = () => send({ type: "pattern", id: st.ch, index: st.pats[st.ch], pattern: pattern() });
  function sendChannel(id) {
    const { patterns, ...data } = st.song.channels[id];
    send({ type: "channel", id, data });
  }

  // ───────────── sliders ─────────────

  const NOTE_LENGTHS = {
    1: "1/16", 2: "1/8", 3: "1/8 dotted", 4: "1/4", 5: "5/16", 6: "1/4 dotted", 7: "7/16", 8: "1/2",
    16: "1 bar", 32: "2 bars", 64: "4 bars", 128: "8 bars",
  };
  const signed = (v) => (v > 0 ? `+${v}` : String(v).replace("-", "−"));
  const FORMAT = {
    pct: (v) => `${Math.round(v * 100)}%`,
    hz: (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)} kHz` : `${Math.round(v)} Hz`),
    time: (v) => (v < 1 ? `${Math.round(v * 1000)} ms` : `${v.toFixed(1)} s`),
    semi: (v) => `${signed(Math.round(v))} st`,
    oct: (v) => `${signed(v)} oct`,
    x: (v) => `×${v.toFixed(2)}`,
    tone: (v) => {
      const p = Math.round((v - 1) * 100);
      return p ? `${Math.abs(p)}% ${p < 0 ? "darker" : "brighter"}` : "Natural";
    },
    pan: (v) => {
      const p = Math.round(v * 100);
      return p ? `${Math.abs(p)}% ${p < 0 ? "L" : "R"}` : "Center";
    },
  };

  /** One labelled control for an entry of PARAMS; calls onChange(key, value). */
  function control([key, label, lo, hi, fallback, format, curve], values, id, onChange) {
    const field = node("label", { className: "tc-control" });
    if (format === "steps") {
      const select = node("select", { id });
      const lengths = Object.keys(NOTE_LENGTHS).map(Number).filter((n) => n >= lo && n <= hi);
      if (!lengths.includes(values[key])) lengths.push(values[key]);
      select.append(...lengths.map((n) => new Option(NOTE_LENGTHS[n] ?? `${n}/16`, n)));
      select.value = values[key];
      select.addEventListener("change", () => onChange(key, Number(select.value)));
      field.append(node("span", { textContent: label }), select);
      return field;
    }
    const whole = format === "oct" || format === "semi";
    const exp = curve === "exp";
    const toPos = (v) => (exp ? Math.log(v / lo) / Math.log(hi / lo) : (v - lo) / (hi - lo));
    const toValue = (p) => {
      const v = exp ? lo * Math.pow(hi / lo, p) : lo + p * (hi - lo);
      return whole ? Math.round(v) : Number(v.toPrecision(5));
    };
    const input = node("input", { type: "range", id, min: 0, max: 1, step: whole ? 1 / (hi - lo) : 0.005, title: "Double-click: default" });
    const out = node("output");
    const show = (v) => {
      out.textContent = FORMAT[format](v);
      input.setAttribute("aria-valuetext", out.textContent);
    };
    const set = (v) => { show(v); onChange(key, v); };
    input.value = toPos(values[key]);
    input.addEventListener("input", () => set(toValue(Number(input.value))));
    input.addEventListener("dblclick", () => { input.value = toPos(fallback); set(fallback); });
    show(values[key]);
    field.append(node("span", {}, label, out), input);
    return field;
  }

  // ───────────── arrangement ─────────────

  function renderArrangement() {
    const { sections } = st.song;
    const grid = el("grid");
    grid.style.gridTemplateColumns = `var(--tc-heads) ${sections.map((s) => `minmax(${Math.max(56, s.bars * 5)}px, ${s.bars}fr)`).join(" ")}`;
    const items = [node("div", { className: "tc-corner" })];
    sections.forEach((s, i) => {
      const b = node("button", { type: "button", className: "tc-section", title: "Play from here. While playing: jump here at the next bar." },
        node("b", { textContent: s.name }), node("span", { textContent: `${s.bars} bars` }));
      b.addEventListener("click", () => {
        selectCell(st.ch, i);
        send({ type: "jump", step: starts()[i] });
      });
      items.push(b);
    });
    for (const { id, name } of E.CHANNELS) {
      const head = node("div", { className: "tc-head" });
      head.dataset.ch = id;
      head.style.setProperty("--c", `var(${COLORS[id]})`);
      const pick = node("button", { type: "button", className: "tc-name", title: "Edit this channel" }, node("i", { className: "swatch" }), name);
      pick.addEventListener("click", () => selectCell(id, st.sec));
      const toggle = (act, letter, title) => {
        const b = node("button", { type: "button", className: "tbtn", textContent: letter, title });
        b.dataset.act = act;
        b.addEventListener("click", () => toggleChannel(id, act));
        return b;
      };
      head.append(pick, toggle("mute", "M", `Mute ${name}`), toggle("solo", "S", `Solo ${name}`), node("div", { className: "tc-level" }, node("i")));
      items.push(head);
      sections.forEach((_, i) => {
        const cell = node("button", { type: "button", className: "tc-cell" });
        cell.dataset.ch = id;
        cell.dataset.sec = i;
        cell.style.setProperty("--c", `var(${COLORS[id]})`);
        items.push(cell);
      });
    }
    grid.replaceChildren(...items);
    paintArrangement();
  }

  /** Brings the existing cells up to date: contents, selection, mute and solo. */
  function paintArrangement() {
    const { sections, channels } = st.song;
    const solo = E.CHANNELS.some((c) => channels[c.id].solo);
    $$("#tc-grid .tc-section").forEach((b, i) => b.classList.toggle("selected", i === st.sec));
    $$("#tc-grid .tc-head").forEach((head) => {
      const c = channels[head.dataset.ch];
      head.classList.toggle("selected", head.dataset.ch === st.ch);
      head.querySelector('[data-act="mute"]').setAttribute("aria-pressed", String(c.mute));
      head.querySelector('[data-act="solo"]').setAttribute("aria-pressed", String(c.solo));
    });
    $$("#tc-grid .tc-cell").forEach((b) => {
      const id = b.dataset.ch, i = Number(b.dataset.sec), cell = sections[i].cells[id], c = channels[id];
      const selected = id === st.ch && i === st.sec;
      b.textContent = cell ? LETTERS[cell.p] + ARROW[cell.f] : "";
      b.classList.toggle("on", Boolean(cell));
      b.classList.toggle("silent", c.mute || (solo && !c.solo));
      b.classList.toggle("selected", selected);
      b.tabIndex = selected ? 0 : -1;
      const move = cell?.f ? `, filter ${cell.f > 0 ? "opens" : "closes"}` : "";
      b.setAttribute("aria-label", `${DEF[id].name}, ${sections[i].name}: ${cell ? `pattern ${LETTERS[cell.p]}${move}` : "silent"}`);
    });
    el("section-name").value = section().name;
    el("section-bars").value = section().bars;
    el("section-left").disabled = st.sec === 0;
    el("section-right").disabled = st.sec === sections.length - 1;
    el("section-delete").disabled = sections.length === 1;
  }

  function toggleChannel(id, act) {
    checkpoint();
    const c = st.song.channels[id];
    c[act] = !c[act];
    sendChannel(id);
    paintArrangement();
  }

  function selectCell(id, sec, focus = false) {
    const moved = sec !== st.sec;
    st.sec = sec;
    const p = section().cells[id]?.p ?? st.pats[id];
    if (id !== st.ch || p !== st.pats[id]) st.note = null;
    st.pats[id] = p;
    if (id !== st.ch) {
      st.ch = id;
      renderSound();
    }
    if (moved && st.loop) setLoop(true);
    paintArrangement();
    renderEditor();
    paintPosition();
    if (focus) $("#tc-grid .tc-cell.selected")?.focus();
  }

  /** what: 0-3 = play that pattern, "erase", "up" / "down" = filter move (`on` false takes it away). */
  function setCell(id, sec, what, on = true) {
    const { cells } = st.song.sections[sec];
    if (what === "erase") delete cells[id];
    else if (typeof what === "number") cells[id] = { p: what, f: cells[id]?.f ?? 0 };
    else if (cells[id]) cells[id].f = on ? (what === "up" ? 1 : -1) : 0;
  }
  function changeCell(what, on) {
    checkpoint();
    setCell(st.ch, st.sec, what, on);
    sendSections();
    selectCell(st.ch, st.sec);
  }

  function setBrush(name) {
    st.brush = name;
    $$("#tc-brushes button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.brush === name)));
    el("grid").classList.toggle("painting", name !== "select");
  }
  $$("#tc-brushes button").forEach((b) => b.addEventListener("click", () => setBrush(b.dataset.brush)));

  // Painting with a brush: every cell the pointer touches, as one undo step.
  el("grid").addEventListener("pointerdown", (e) => {
    const first = e.target.closest(".tc-cell");
    if (!first || e.button !== 0 || st.brush === "select") return;
    e.preventDefault();
    checkpoint();
    const what = "0123".includes(st.brush) ? Number(st.brush) : st.brush;
    // A filter brush on a cell that already has this move takes it away, for the whole stroke.
    const on = st.song.sections[first.dataset.sec].cells[first.dataset.ch]?.f !== (what === "up" ? 1 : -1);
    let last = null;
    const paint = (cell) => {
      if (!cell || cell === last) return;
      last = cell;
      setCell(cell.dataset.ch, Number(cell.dataset.sec), what, on);
      sendSections();
      selectCell(cell.dataset.ch, Number(cell.dataset.sec));
    };
    paint(first);
    drag((ev) => paint(document.elementFromPoint(ev.clientX, ev.clientY)?.closest("#tc-grid .tc-cell")));
  });
  el("grid").addEventListener("click", (e) => {
    const cell = e.target.closest(".tc-cell");
    if (cell && (st.brush === "select" || e.detail === 0)) selectCell(cell.dataset.ch, Number(cell.dataset.sec), true);
  });
  el("grid").addEventListener("keydown", (e) => {
    if (!e.target.closest(".tc-cell") || e.ctrlKey || e.metaKey || e.altKey) return;
    const cell = section().cells[st.ch];
    const go = { ArrowLeft: [0, -1], ArrowRight: [0, 1], ArrowUp: [-1, 0], ArrowDown: [1, 0] }[e.key];
    if (go) {
      const next = E.CHANNELS[E.CHANNELS.findIndex((c) => c.id === st.ch) + go[0]], sec = st.sec + go[1];
      if (next && st.song.sections[sec]) selectCell(next.id, sec, true);
    } else if ("1234".includes(e.key)) changeCell(Number(e.key) - 1);
    else if (["0", "Delete", "Backspace"].includes(e.key)) changeCell("erase");
    else if (e.key.toLowerCase() === "f") {
      if (cell) changeCell(cell.f === 1 ? "down" : "up", cell.f !== -1); // opens, closes, none
    } else return;
    e.preventDefault();
    e.stopPropagation();
  });

  /** Rename, resize, move, copy or delete sections: fn gets the list. */
  function changeSections(fn) {
    checkpoint();
    fn(st.song.sections);
    sendSections();
    if (st.loop) setLoop(true);
    renderArrangement();
    renderEditor();
    paintPosition();
  }
  const freshId = () => Math.max(...st.song.sections.map((s) => s.id)) + 1;
  const insertSection = (list, s) => { st.sec++; list.splice(st.sec, 0, s); };
  const moveSection = (by) => changeSections((list) => {
    const [s] = list.splice(st.sec, 1);
    st.sec += by;
    list.splice(st.sec, 0, s);
  });
  el("section-name").addEventListener("change", (e) => {
    const name = e.target.value.trim();
    if (name) changeSections(() => (section().name = name));
    else e.target.value = section().name;
  });
  el("section-bars").addEventListener("change", (e) => changeSections(() => (section().bars = Number(e.target.value))));
  el("section-left").addEventListener("click", () => moveSection(-1));
  el("section-right").addEventListener("click", () => moveSection(1));
  el("section-copy").addEventListener("click", () => changeSections((list) => insertSection(list, { ...structuredClone(section()), id: freshId() })));
  el("section-add").addEventListener("click", () => changeSections((list) => insertSection(list, { id: freshId(), name: `Part ${list.length + 1}`, bars: 8, cells: {} })));
  el("section-delete").addEventListener("click", () => changeSections((list) => {
    list.splice(st.sec, 1);
    st.sec = Math.min(st.sec, list.length - 1);
  }));

  // ───────────── vocals ─────────────

  const sayVocal = (text, options) => setMsg(el("vocal-msg"), text, options);
  // The recordings themselves: key -> samples. One never changes, so undo and the draft only have to remember its key.
  const takes = new Map();
  const shaped = new Map(); // finished voices, by recording and settings
  const converting = new Set(); // recordings the voice service is working on
  let recording = null; // what stops it

  /** The recording a vocal is made from: the AI voices are recordings of their own. */
  const sourceKey = (v) => (V.VOICES[v.voice].ai ? `${v.take}-${v.voice}` : v.take);
  const sourceKeys = (song) => [...new Set(song.vocals.flatMap((v) => [v.take, sourceKey(v)]))];

  // The recordings survive a reload in the browser's database; they are too large for localStorage.
  const takeStore = (mode, fn) => new Promise((resolve, reject) => {
    const open = indexedDB.open("trance-studio", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("takes", { keyPath: "key" });
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result, tx = db.transaction("takes", mode), request = fn(tx.objectStore("takes"));
      tx.oncomplete = () => { db.close(); resolve(request?.result); };
      tx.onabort = () => { db.close(); reject(tx.error); };
    };
  });
  function keepTake(key, data) {
    takes.set(key, data);
    takeStore("readwrite", (store) => store.put({ key, data, at: Date.now() })).catch(() => {}); // private mode: until the reload
  }
  /** Fetches the recordings of the draft, and deletes the ones no draft has used for a day. */
  async function restoreTakes() {
    const { song } = st, used = new Set(sourceKeys(song));
    const stored = await takeStore("readonly", (store) => store.getAll()).catch(() => []);
    for (const { key, data } of stored) if (used.has(key)) takes.set(key, data);
    const old = stored.filter((t) => !used.has(t.key) && Date.now() - t.at > 86_400_000);
    if (old.length) takeStore("readwrite", (store) => old.forEach((t) => store.delete(t.key))).catch(() => {});
    if (!used.size || st.song !== song) return;
    if (dropMissing(song)) sayVocal("Some recordings of this draft are no longer stored in the browser.", { error: true });
    refreshVocals();
  }
  /** Takes vocals without a recording out of a song. Returns how many. */
  function dropMissing(song) {
    let dropped = 0;
    for (let row = song.vocals.length - 1; row >= 0; row--) {
      const v = song.vocals[row];
      if (!takes.has(v.take)) {
        S.removeVocal(song, row);
        dropped++;
      } else if (!takes.has(sourceKey(v))) v.voice = "original";
    }
    return dropped;
  }

  // In saved tracks and files the recordings are part of the song.
  const packSong = () => ({ ...st.song, audio: Object.fromEntries(sourceKeys(st.song).map((key) => [key, V.encode(takes.get(key))])) });
  function unpackSong(raw) {
    const song = S.normalizeSong(raw);
    for (const key of sourceKeys(song)) {
      if (takes.has(key) || typeof raw.audio?.[key] !== "string") continue;
      try { keepTake(key, V.decode(raw.audio[key])); } catch { /* damaged: counts as missing */ }
    }
    const dropped = dropMissing(song);
    sayVocal(dropped ? "This track was saved without some of its recordings." : "", { error: true });
    return song;
  }

  /** What a vocal sounds like, as samples at V.RATE. */
  function sound(v) {
    const { song } = st, source = takes.get(sourceKey(v));
    if (!source) return new Float32Array(0); // still being restored
    const musical = v.voice === "robot" || v.voice === "tuned";
    const key = JSON.stringify([sourceKey(v), v.voice, v.pitch, v.size, v.speed, musical && [song.key, song.scale]]);
    if (!shaped.has(key)) {
      if (shaped.size >= 24) shaped.delete(shaped.keys().next().value);
      shaped.set(key, V.shape(source, v, {
        rootHz: E.midiHz(E.rootMidi(song.key) + 12),
        scaleHz: Array.from({ length: 29 }, (_, degree) => E.midiHz(E.degreeMidi(song, degree, 1))),
      }));
    }
    return shaped.get(key);
  }
  const samples = () => st.song.vocals.map((v) => ({ data: sound(v), rate: V.RATE }));
  const sendSamples = () => { if (st.send) send({ type: "samples", samples: samples() }); };

  /** After any change to the vocals: sound engine, arrangement, card and editor. */
  function refreshVocals({ rebuild = true } = {}) {
    sendSamples();
    st.song.channels.vocal.patterns.forEach((p, index) => send({ type: "pattern", id: "vocal", index, pattern: p }));
    sendSections();
    if (rebuild) renderVocals();
    else paintVocals();
    paintArrangement();
    if (st.ch === "vocal") {
      st.note = null;
      renderEditor();
    }
  }

  const VOICE_CONTROLS = [
    ["pitch", "Pitch", -12, 12, 0, "semi"],
    ["size", "Timbre", 0.7, 1.4, 1, "tone", "exp"],
    ["speed", "Speed", 0.5, 1.6, 1, "x", "exp"],
  ];
  const ECHO_CONTROLS = ["echo", "echoTime", "repeats", "room"], STRIP_CONTROLS = ["volume", "reverb"];

  function renderVocals() {
    const { vocals } = st.song;
    el("vocal-empty").hidden = vocals.length > 0;
    el("vocal-effects").hidden = !vocals.length;
    el("record").disabled = !recording && vocals.length >= S.MAX_VOCALS;
    el("vocal-file").disabled = vocals.length >= S.MAX_VOCALS;
    el("vocal-list").replaceChildren(...vocals.map((v, row) => {
      const listen = node("button", { type: "button", className: "btn ghost icon small", textContent: "▶", title: "Listen, with the effects" });
      listen.setAttribute("aria-label", `Listen to ${v.name}`);
      listen.addEventListener("click", () => listenTo(row));
      const name = node("input", { value: v.name, maxLength: 100, autocomplete: "off" });
      name.setAttribute("aria-label", "Name of the recording");
      name.addEventListener("change", () => {
        checkpoint();
        v.name = name.value = name.value.trim() || v.name;
        if (st.ch === "vocal") renderEditor();
      });
      const places = node("div", { className: "tc-places" });
      places.setAttribute("role", "group");
      places.setAttribute("aria-label", `Where ${v.name} plays`);
      for (const [place, { name: label, hint }] of Object.entries(S.PLACES)) {
        const b = node("button", { type: "button", className: "btn ghost small", textContent: label, title: hint });
        b.dataset.place = place;
        b.addEventListener("click", () => togglePlace(row, place));
        places.append(b);
      }
      const remove = node("button", { type: "button", className: "btn ghost small danger", textContent: "Remove" });
      remove.addEventListener("click", () => {
        checkpoint();
        S.removeVocal(st.song, row);
        refreshVocals();
        sayVocal(`Removed “${v.name}”. Undo brings it back.`);
      });

      const select = node("select", { id: `tc-voice-${row}`, disabled: converting.has(v.take) });
      select.append(...Object.entries(V.VOICES).map(([id, voice]) => new Option(voice.name, id)));
      select.value = v.voice;
      select.addEventListener("change", () => setVoice(v, select));
      const controls = node("div", { className: "tc-controls" },
        node("label", { className: "tc-control" }, node("span", { textContent: "Voice" }), select),
        ...VOICE_CONTROLS.map((c) => control(c, v, `tc-voice-${c[0]}-${row}`, (key, value) => tuneVoice(v, key, value))));
      return node("div", { className: "tc-vocal" },
        node("div", { className: "tc-tools" }, listen, name, node("span", { className: "hint" }), places, remove), controls);
    }));
    paintVocals();
    renderEcho();
  }

  /** Brings the rows up to date without rebuilding them, so a slider can stay in the hand. */
  function paintVocals() {
    const { song } = st, places = S.vocalPlaces(song);
    [...el("vocal-list").children].forEach((box, row) => {
      box.querySelector(".hint").textContent = `${song.vocals[row].seconds.toFixed(1)} s`;
      for (const b of box.querySelectorAll("[data-place]")) {
        const { p, name, hint } = S.PLACES[b.dataset.place], on = places[b.dataset.place].includes(row);
        const cut = on && !song.channels.vocal.patterns[p].notes.some((n) => n.d === row && n.l >= S.vocalSteps(song, row));
        b.setAttribute("aria-pressed", String(on));
        b.textContent = cut ? `${name} (cut off)` : name;
        b.title = cut ? "There is not enough room for the whole recording" : hint;
      }
    });
  }

  function renderEcho() {
    const c = st.song.channels.vocal;
    fillPresets(el("vocal-preset"), "vocal");
    const change = (target) => (key, value) => {
      checkpoint(`vocal.${key}`);
      target[key] = value;
      sendChannel("vocal");
      if (target === c.params) fillPresets(el("vocal-preset"), "vocal");
      if (st.ch === "vocal") renderSound();
    };
    const pick = (list, keys) => keys.map((key) => list.find((p) => p[0] === key));
    el("vocal-echo").replaceChildren(
      ...pick(E.PARAMS.vocal, ECHO_CONTROLS).map((p) => control(p, c.params, `tc-v-${p[0]}`, change(c.params))),
      ...pick(E.PARAMS.strip, STRIP_CONTROLS).map((p) => control(p, c, `tc-v-${p[0]}`, change(c))));
  }
  el("vocal-preset").addEventListener("change", (e) => applyPreset("vocal", e.target.value));

  async function listenTo(row) {
    if (st.playing) stop();
    try {
      await wakeAudio();
      send({ type: "preview", id: "vocal", degree: row, len: S.vocalSteps(st.song, row) });
      restAudio();
    } catch (err) {
      sayVocal(`Could not open the audio output: ${err.message}`, { error: true });
    }
  }

  function togglePlace(row, place) {
    const rows = S.vocalPlaces(st.song)[place], add = !rows.includes(row);
    checkpoint();
    const sections = S.placeVocals(st.song, place, add ? [...rows, row] : rows.filter((r) => r !== row));
    if (add && sections.length) selectCell("vocal", st.song.sections.indexOf(sections[0]));
    refreshVocals({ rebuild: false });
    const { name, hint } = S.PLACES[place], done = !add || S.vocalPlaces(st.song)[place].includes(row);
    if (!sections.length) sayVocal(`This track has no place for “${name}” (${hint.toLowerCase()}).`, { error: true });
    else if (!done) sayVocal(`There is no room left for it in “${name}”. Shorten or remove another recording there.`, { error: true });
    else sayVocal(add ? `Plays in: ${sections.map((s) => s.name).join(", ")}. Press Space to listen.` : "");
  }

  /** Computes a vocal again after its settings changed. It may last longer or shorter now. */
  function reshape(v) {
    S.keepingPlaces(st.song, () => (v.seconds = Math.max(0.1, sound(v).length / V.RATE)));
    refreshVocals({ rebuild: false });
  }
  let tuning = 0;
  function tuneVoice(v, key, value) {
    checkpoint(`voice.${v.take}.${key}`);
    v[key] = value;
    clearTimeout(tuning); // computing the voice takes a moment: not for every pixel of the slider
    tuning = setTimeout(() => { if (st.song.vocals.includes(v)) reshape(v); }, 120);
  }

  /** The recording in one of the AI voices, from the voice service. */
  async function convertVoice(data, voice) {
    const body = new FormData();
    body.append("source", new File([V.toWav(data)], "vocal.wav", { type: "audio/wav" }));
    body.append("voice", voice);
    const resp = await fetch("/api/trance-voice/", { method: "POST", headers: { "X-CSRFToken": csrfToken() }, body });
    if (!resp.ok) throw new Error(errorText(await resp.json().catch(() => ({ detail: `${resp.status} ${resp.statusText}` }))));
    return toSamples(await resp.blob());
  }

  async function setVoice(v, select) {
    const voice = select.value, { name, ai } = V.VOICES[voice], key = `${v.take}-${voice}`;
    if (ai && !takes.has(key)) {
      select.value = v.voice; // until the new one is there
      select.disabled = true;
      converting.add(v.take);
      sayVocal(`${name} is learning “${v.name}”. The first time the service has to start, which can take a few minutes. You can go on working.`, { busy: true });
      try {
        keepTake(key, await convertVoice(takes.get(v.take), voice));
        sayVocal(`“${v.name}” is now spoken by ${name}.`);
      } catch (err) {
        sayVocal(`Could not change the voice: ${err.message}`, { error: true });
        return;
      } finally {
        converting.delete(v.take);
        renderVocals();
      }
      v = st.song.vocals.find((other) => other.take === v.take); // undo replaces the whole song
      if (!v) return;
    }
    checkpoint();
    v.voice = voice;
    if (ai) refreshVocals(); // its select was rebuilt with the old voice
    reshape(v);
  }

  /** Any audio the browser can read, as a trimmed and levelled mono recording. */
  async function toSamples(blob) {
    const ctx = new OfflineAudioContext(1, 1, V.RATE); // decoding also converts to its rate
    const audio = await ctx.decodeAudioData(await blob.arrayBuffer()).catch(() => { throw new Error("The browser can't read this audio format."); });
    const mono = new Float32Array(Math.min(audio.length, 60 * V.RATE));
    for (let c = 0; c < audio.numberOfChannels; c++) {
      const side = audio.getChannelData(c);
      for (let i = 0; i < mono.length; i++) mono[i] += side[i] / audio.numberOfChannels;
    }
    return V.prepare(mono);
  }

  async function addVocal(blob, name) {
    try {
      const data = await toSamples(blob), { song } = st;
      if (song.vocals.length >= S.MAX_VOCALS) throw new Error(`A track can have ${S.MAX_VOCALS} recordings.`);
      const take = Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
      keepTake(take, data);
      checkpoint();
      const row = song.vocals.push({ name, take, voice: "original", pitch: 0, size: 1, speed: 1, seconds: data.length / V.RATE }) - 1;
      // The first one goes where vocals work best, others to places that are still free.
      const now = S.vocalPlaces(song), wanted = row ? Object.keys(now).filter((place) => !now[place].length) : ["quiet", "drop"];
      const used = wanted.filter((place) => S.placeVocals(song, place, [row]).length);
      if (used.length) selectCell("vocal", song.sections.findIndex((s) => s.cells.vocal?.p === S.PLACES[used[0]].p));
      refreshVocals();
      const where = used.map((place) => `“${S.PLACES[place].name}”`).join(" and ");
      sayVocal(`“${name}” is ${(data.length / V.RATE).toFixed(1)} s long. ${where ? `It plays in ${where}: press Space to listen.` : "Choose where it should play."}`);
    } catch (err) {
      sayVocal(err.message, { error: true });
    }
  }

  async function record() {
    if (recording) return recording();
    if (!navigator.mediaDevices?.getUserMedia) {
      return sayVocal("Recording needs a secure page: open the toolbox via http://localhost or HTTPS. An audio file works here too.", { error: true });
    }
    const button = el("record"), label = button.querySelector(".label");
    button.disabled = true; // while the browser asks for permission
    if (st.playing) stop();
    (await st.audio)?.suspend(); // or the music's echoes would be on the recording
    let stream;
    try {
      const audio = { echoCancellation: false, autoGainControl: false, noiseSuppression: true };
      const mic = storage("mic"); // chosen under Speech to text
      if (mic) audio.deviceId = { ideal: mic };
      stream = await navigator.mediaDevices.getUserMedia({ audio });
    } catch (err) {
      button.disabled = false;
      return sayVocal(`Could not open the microphone: ${err.message}`, { error: true });
    }
    const [mimeType] = MIME_TYPES.find(([m]) => MediaRecorder.isTypeSupported(m)) ?? [""];
    const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : {}), chunks = [], started = performance.now();
    const tick = () => {
      const left = V.MAX_SECONDS - (performance.now() - started) / 1000;
      label.textContent = `Stop (${Math.max(0, Math.ceil(left))} s left)`;
      if (left <= 0) recording?.();
    };
    const timer = setInterval(tick, 100);
    recorder.ondataavailable = (e) => chunks.push(e.data);
    recorder.onstop = () => {
      clearInterval(timer);
      stream.getTracks().forEach((t) => t.stop());
      recording = null;
      button.setAttribute("aria-pressed", "false");
      label.textContent = "Record";
      button.disabled = false;
      addVocal(new Blob(chunks, { type: recorder.mimeType }), `Vocal ${st.song.vocals.length + 1}`);
    };
    recording = () => { if (recorder.state !== "inactive") recorder.stop(); };
    recorder.start();
    button.disabled = false;
    button.setAttribute("aria-pressed", "true");
    tick();
    return sayVocal(`Recording from ${stream.getAudioTracks()[0]?.label || "the microphone"}… Silence at both ends is cut off.`);
  }
  el("record").addEventListener("click", record);
  el("vocal-file").addEventListener("change", async (e) => {
    const [file] = e.target.files;
    e.target.value = "";
    if (!file) return;
    if (file.size > 50e6) sayVocal("This file is too large. Use a clip of a few seconds.", { error: true });
    else await addVocal(file, file.name.replace(/\.[^.]*$/, "").slice(0, 100) || "Vocal");
  });

  // ───────────── pattern editor ─────────────

  function renderEditor() {
    const def = DEF[st.ch], p = st.pats[st.ch], letter = LETTERS[p], hits = def.kind === "hits";
    const users = new Set(st.song.sections.filter((s) => s.cells[st.ch]?.p === p).map((s) => s.name));
    el("channel").textContent = def.name;
    $$("#tc-tabs button").forEach((b, i) => b.setAttribute("aria-checked", String(i === p)));
    el("bars").value = pattern().bars;
    el("use").hidden = section().cells[st.ch]?.p === p;
    el("use").textContent = `Use ${letter} in “${section().name}”`;
    el("used").textContent = users.size ? `Pattern ${letter} plays in: ${[...users].join(", ")}` : `Pattern ${letter} isn't used in the arrangement yet.`;
    el("steps").hidden = el("help-hits").hidden = !hits;
    const vocal = def.kind === "vocal", nothing = vocal && !st.song.vocals.length;
    el("roll").hidden = el("note-tools").hidden = hits || nothing;
    el("help-roll").hidden = hits || vocal;
    el("help-vocal").hidden = !vocal;
    el("generate").disabled = nothing;
    el("transpose").hidden = def.kind !== "notes";
    el("paste").disabled = st.clip?.kind !== def.kind;
    if (hits) renderSteps();
    else if (!nothing) renderRoll();
  }

  // Drums: one button per step.
  const loudness = (n) => (!n ? "off" : n.v > 0.9 ? "accent" : n.v < 0.55 ? "soft" : "normal");
  const AFTER = { off: 0.8, normal: 1, accent: 0.45, soft: 0 }; // velocity a click makes of a step

  function renderSteps() {
    const pat = pattern(), count = pat.bars * 16;
    const at = new Map(pat.notes.map((n) => [n.s, n]));
    const box = el("steps");
    if (box.children.length !== count) {
      box.replaceChildren(...Array.from({ length: count }, (_, s) => {
        const b = node("button", { type: "button" });
        b.dataset.s = s;
        return b;
      }));
    }
    box.style.setProperty("--c", `var(${COLORS[st.ch]})`);
    st.nowStep = -1;
    [...box.children].forEach((b, s) => {
      b.className = `tc-step ${loudness(at.get(s))}`;
      b.setAttribute("aria-label", `Bar ${Math.floor(s / 16) + 1}, step ${(s % 16) + 1}: ${loudness(at.get(s))}`);
    });
  }
  const nextVelocity = (s) => AFTER[loudness(pattern().notes.find((n) => n.s === s))];
  function setStep(s, v) {
    const pat = pattern();
    pat.notes = pat.notes.filter((n) => n.s !== s);
    if (v) pat.notes.push({ s, d: 0, l: 1, v, g: 0 });
    pat.notes.sort((a, b) => a.s - b.s);
    sendPattern();
    renderSteps();
  }
  el("steps").addEventListener("pointerdown", (e) => {
    const first = e.target.closest(".tc-step");
    if (!first || e.button !== 0) return;
    e.target.releasePointerCapture?.(e.pointerId); // touch: let the drag reach the other steps
    checkpoint();
    const v = nextVelocity(Number(first.dataset.s));
    let last = null;
    const paint = (b) => {
      if (!b || b === last) return;
      last = b;
      setStep(Number(b.dataset.s), v);
    };
    paint(first);
    if (v) preview(0, 1);
    drag((ev) => paint(document.elementFromPoint(ev.clientX, ev.clientY)?.closest("#tc-steps .tc-step")));
  });
  el("steps").addEventListener("click", (e) => { // keyboard only: the pointer is handled above
    const b = e.target.closest(".tc-step");
    if (!b || e.detail !== 0) return;
    checkpoint();
    setStep(Number(b.dataset.s), nextVelocity(Number(b.dataset.s)));
  });

  // Piano roll: rows are scale degrees, so every note fits the key, or the kinds of effects, or the recordings.
  const roll = { cw: 16, rh: 14, lo: 0, hi: 0 };
  const rollCanvas = el("roll-canvas");
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  function sizeRoll(canvas, w, h) {
    const dpr = devicePixelRatio || 1;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    canvas.style.width = `${w}px`;
    canvas.style.height = `${h}px`;
    const g = canvas.getContext("2d");
    g.scale(dpr, dpr);
    return g;
  }

  function renderRoll() {
    if (panel.hidden) return;
    const def = DEF[st.ch], pat = pattern(), steps = pat.bars * 16;
    const names = { fx: E.FX_KINDS, vocal: st.song.vocals.map((v) => v.name) }[def.kind];
    [roll.lo, roll.hi] = names ? [0, names.length - 1] : S.DEGREES.notes;
    roll.rh = names ? 28 : 14;
    roll.cw = Math.max(12, el("roll-scroll").clientWidth / steps);
    const rows = roll.hi - roll.lo + 1, w = steps * roll.cw, h = rows * roll.rh;
    const [text, muted, border, surface, bg, accent, color] = ["--text", "--muted", "--border", "--surface", "--bg", "--accent", COLORS[st.ch]].map(css);

    const keys = sizeRoll(el("roll-keys"), names ? 84 : 44, h);
    const g = sizeRoll(rollCanvas, w, h);
    keys.font = "11px system-ui, sans-serif";
    keys.textBaseline = "middle";
    for (let row = 0; row < rows; row++) {
      const d = roll.hi - row, y = row * roll.rh, root = !names && d % 7 === 0;
      g.fillStyle = row % 2 ? surface : bg;
      g.fillRect(0, y, w, roll.rh);
      if (root) {
        g.globalAlpha = 0.12;
        g.fillStyle = color;
        g.fillRect(0, y, w, roll.rh);
        g.globalAlpha = 1;
      }
      const midi = names ? 0 : E.degreeMidi(st.song, d, def.octave + (channel().params.octave ?? 0));
      keys.fillStyle = root || names ? text : muted;
      keys.fillText(names ? (names[d].length > 12 ? `${names[d].slice(0, 11)}…` : names[d]) : E.NOTE_NAMES[midi % 12] + (Math.floor(midi / 12) - 1), 6, y + roll.rh / 2 + 0.5);
    }
    for (let s = 0; s <= steps; s++) {
      g.globalAlpha = s % 4 === 0 ? 1 : 0.4;
      g.fillStyle = s % 16 === 0 ? muted : border;
      g.fillRect(Math.round(s * roll.cw), 0, 1, h);
    }
    for (const n of pat.notes) {
      const x = n.s * roll.cw + 1, y = (roll.hi - n.d) * roll.rh + 1, nw = Math.max(4, n.l * roll.cw - 1), nh = roll.rh - 2;
      g.beginPath();
      g.roundRect(x, y, nw, nh, 3);
      g.globalAlpha = 0.35 + 0.65 * n.v;
      g.fillStyle = color;
      g.fill();
      g.globalAlpha = 1;
      if (n === st.note) {
        g.strokeStyle = accent;
        g.lineWidth = 2;
        g.stroke();
      }
      if (n.v > 0.9) { // accent: a bar at its start
        g.fillStyle = text;
        g.fillRect(x + 2, y + 2, 2, nh - 4);
      }
      const from = n.g && pat.notes.filter((m) => m.s < n.s).pop();
      if (from) { // slide: a line coming in from the note before
        g.strokeStyle = text;
        g.lineWidth = 1.5;
        g.beginPath();
        g.moveTo(Math.min(x, (from.s + from.l) * roll.cw), (roll.hi - from.d + 0.5) * roll.rh);
        g.lineTo(x + 4, y + nh / 2);
        g.stroke();
      }
    }

    const n = st.note;
    for (const name of ["accent", "slide", "note-delete"]) el(name).disabled = !n;
    el("slide").hidden = def.type !== "mono";
    el("accent").setAttribute("aria-pressed", String(Boolean(n) && n.v > 0.9));
    el("slide").setAttribute("aria-pressed", String(Boolean(n?.g)));
  }

  /** After a change by hand: sorts, drops doubles, keeps the selected note selected. */
  function settle() {
    const pat = pattern(), n = st.note;
    // The note just edited wins over another one in its place.
    const notes = n ? [n, ...pat.notes.filter((x) => x !== n)] : pat.notes;
    pat.notes = S.tidy(notes, pat.bars * 16, DEF[st.ch]);
    st.note = n ? pat.notes.find((x) => x.s === n.s && x.d === n.d) ?? null : null;
    sendPattern();
    renderRoll();
    if (st.ch === "vocal") paintVocals();
  }
  function editNote(fn, key) {
    if (!st.note) return;
    checkpoint(key);
    fn(st.note);
    settle();
  }
  function deleteNote(n = st.note) {
    if (!n) return;
    checkpoint();
    pattern().notes = pattern().notes.filter((x) => x !== n);
    st.note = null;
    settle();
  }
  const toggleAccent = () => editNote((n) => (n.v = n.v > 0.9 ? 0.75 : 1));
  const toggleSlide = () => { if (DEF[st.ch].type === "mono") editNote((n) => (n.g = n.g ? 0 : 1)); };
  el("accent").addEventListener("click", toggleAccent);
  el("slide").addEventListener("click", toggleSlide);
  el("note-delete").addEventListener("click", () => deleteNote());

  const within = (x, lo, hi) => Math.min(hi, Math.max(lo, x));
  function rollAt(e) {
    const r = rollCanvas.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    const s = within(Math.floor(x / roll.cw), 0, pattern().bars * 16 - 1);
    const d = within(roll.hi - Math.floor(y / roll.rh), roll.lo, roll.hi);
    const n = pattern().notes.findLast((m) => m.d === d && s >= m.s && s < m.s + m.l);
    const edge = Boolean(n) && (n.s + n.l) * roll.cw - x < Math.min(7, (n.l * roll.cw) / 3);
    return { s, d, n, edge };
  }

  let madeAt = -Infinity; // when a press last created a note: a double click must not remove it again
  rollCanvas.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const at = rollAt(e), def = DEF[st.ch], steps = pattern().bars * 16;
    let changed = false;
    // One undo step per drag, and none for a click that only selects.
    const touch = () => { if (!changed) { changed = true; checkpoint(); } };
    const resize = !at.n || at.edge;
    if (at.n) st.note = at.n;
    else {
      touch();
      madeAt = performance.now();
      const pat = pattern();
      if (def.type === "mono" || def.kind === "vocal") pat.notes = pat.notes.filter((n) => n.s !== at.s);
      st.note = { s: at.s, d: at.d, l: st.lastLen, v: 0.75, g: 0 };
      if (def.kind === "fx") st.note.l = Math.max(4, st.lastLen);
      if (def.kind === "vocal") st.note.l = Math.min(steps - at.s, S.vocalSteps(st.song, at.d));
      pat.notes.push(st.note);
      preview(at.d, st.note.l);
    }
    const n = st.note, grab = at.s - n.s;
    renderRoll();
    drag((ev) => {
      const to = rollAt(ev);
      if (resize) {
        const l = within(to.s - n.s + 1, 1, steps - n.s);
        if (l === n.l || (!at.n && to.s === at.s)) return;
        touch();
        n.l = l;
      } else {
        const s = within(to.s - grab, 0, steps - 1);
        if (s === n.s && to.d === n.d) return;
        touch();
        if (to.d !== n.d) preview(to.d, n.l);
        n.s = s;
        n.d = to.d;
      }
      renderRoll();
    }, () => {
      if (!changed) return;
      if (def.kind !== "vocal") st.lastLen = Math.min(16, n.l);
      settle();
    });
  });
  rollCanvas.addEventListener("pointermove", (e) => {
    if (e.buttons) return;
    const { n, edge } = rollAt(e);
    rollCanvas.style.cursor = edge ? "ew-resize" : n ? "grab" : "crosshair";
  });
  rollCanvas.addEventListener("dblclick", (e) => { if (performance.now() - madeAt > 700) deleteNote(rollAt(e).n ?? null); });
  rollCanvas.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    deleteNote(rollAt(e).n ?? null);
  });
  rollCanvas.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const steps = pattern().bars * 16, key = e.key.toLowerCase();
    const dx = { ArrowLeft: -1, ArrowRight: 1 }[e.key], dy = { ArrowDown: -1, ArrowUp: 1 }[e.key];
    if ((dx || dy) && !st.note) {
      st.note = pattern().notes[0] ?? null;
      renderRoll();
    } else if (dx && e.shiftKey) editNote((n) => (n.l = within(n.l + dx, 1, steps - n.s)), "note-size");
    else if (dx) editNote((n) => (n.s = within(n.s + dx, 0, steps - 1)), "note-move");
    else if (dy) {
      editNote((n) => (n.d = within(n.d + dy, roll.lo, roll.hi)), "note-move");
      preview(st.note.d, st.note.l);
    } else if (e.key === "Delete" || e.key === "Backspace") deleteNote();
    else if (key === "a") toggleAccent();
    else if (key === "s") toggleSlide();
    else return;
    e.preventDefault();
    e.stopPropagation();
  });

  /** Changes a whole pattern: fn gets the pattern, or returns another one to put in its place. */
  function changePattern(fn) {
    checkpoint();
    st.note = null;
    const list = channel().patterns, i = st.pats[st.ch];
    const other = fn(list[i]);
    if (other) list[i] = other;
    list[i].notes = S.tidy(list[i].notes, list[i].bars * 16, DEF[st.ch]);
    sendPattern();
    renderEditor();
    if (st.ch === "vocal") paintVocals();
  }
  el("bars").addEventListener("change", (e) => changePattern((p) => {
    const old = p.bars, notes = [...p.notes];
    p.bars = Number(e.target.value);
    // Longer: the pattern repeats into the new bars, so there is something to vary.
    for (let from = old; from < p.bars; from += old) p.notes.push(...notes.map((n) => ({ ...n, s: n.s + from * 16 })));
  }));
  el("generate").addEventListener("click", () => changePattern(() =>
    S.generatePatterns(st.song, st.ch, Math.floor(Math.random() * 2 ** 32))[st.pats[st.ch]]));
  el("clear").addEventListener("click", () => changePattern((p) => { p.notes = []; }));
  el("copy").addEventListener("click", () => {
    st.clip = { kind: DEF[st.ch].kind, pattern: structuredClone(pattern()) };
    el("paste").disabled = false;
    say(`Copied pattern ${LETTERS[st.pats[st.ch]]} of ${DEF[st.ch].name}.`);
  });
  el("paste").addEventListener("click", () => changePattern(() => structuredClone(st.clip.pattern)));
  $$("#tc-transpose button").forEach((b) => b.addEventListener("click", () => {
    const by = Number(b.dataset.by), [lo, hi] = S.DEGREES.notes;
    if (pattern().notes.some((n) => n.d + by < lo || n.d + by > hi)) say("Some notes would leave the range of the piano roll.", { error: true });
    else changePattern((p) => { p.notes.forEach((n) => (n.d += by)); });
  }));
  $$("#tc-tabs button").forEach((b, i) => b.addEventListener("click", () => {
    st.pats[st.ch] = i;
    st.note = null;
    renderEditor();
    paintPosition();
  }));
  el("use").addEventListener("click", () => changeCell(st.pats[st.ch]));

  // ───────────── sounds and mixer ─────────────

  /** The channel's presets, with the one that matches its sound selected. */
  function fillPresets(select, id) {
    const presets = S.PRESETS[id], { params } = st.song.channels[id];
    const current = Object.keys(presets).find((name) => Object.entries(presets[name]).every(([k, v]) => params[k] === v));
    select.replaceChildren(...Object.keys(presets).map((name) => new Option(name, name)));
    if (current) select.value = current;
    else select.prepend(new Option("Custom", "", true, true));
  }
  function applyPreset(id, name) {
    const preset = S.PRESETS[id][name];
    if (!preset) return;
    checkpoint();
    Object.assign(st.song.channels[id].params, preset);
    sendChannel(id);
    if (id === "vocal") renderEcho();
    if (id === st.ch) {
      renderSound();
      renderEditor();
    }
  }

  function renderSound() {
    const def = DEF[st.ch], c = channel();
    fillPresets(el("preset"), st.ch);
    const change = (target) => (key, value) => {
      checkpoint(`${st.ch}.${key}`);
      target[key] = value;
      sendChannel(st.ch);
      if (target === c.params) fillPresets(el("preset"), st.ch);
      if (st.ch === "vocal") renderEcho();
      if (key === "octave") renderRoll(); // the note names move with it
    };
    el("params").replaceChildren(...E.PARAMS[def.type].map((p) => control(p, c.params, `tc-p-${p[0]}`, change(c.params))));
    // The kick is what the others duck under, and the vocals have an echo of their own.
    const strip = E.PARAMS.strip.filter(([key]) => key !== { kick: "duck", vocal: "delay" }[st.ch]);
    el("strip").replaceChildren(...strip.map((p) => control(p, c, `tc-s-${p[0]}`, change(c))));
  }
  el("preset").addEventListener("change", (e) => {
    applyPreset(st.ch, e.target.value);
    preview(0, st.ch === "vocal" && st.song.vocals.length ? S.vocalSteps(st.song, 0) : 2);
  });

  function renderGlobals() {
    const { song } = st;
    for (const key of ["name", "bpm", "key", "scale", "swing"]) el(key).value = song[key];
    el("save-copy").hidden = st.savedId === null;
    el("mix").replaceChildren(...E.PARAMS.mix.map((p) => control(p, song.mix, `tc-m-${p[0]}`, (key, value) => {
      checkpoint(`mix.${key}`);
      song.mix[key] = value;
      sendGlobals();
    })));
  }
  function changeGlobal(key, value) {
    checkpoint(key);
    S.keepingPlaces(st.song, () => (st.song[key] = value));
    sendGlobals();
    if (key !== "swing" && st.song.vocals.length) refreshVocals({ rebuild: false }); // tempo: other note lengths; key: tuned voices
    renderEditor();
    paintPosition();
  }
  el("bpm").addEventListener("change", (e) => {
    e.target.value = within(Number(e.target.value) || st.song.bpm, 60, 200);
    changeGlobal("bpm", Number(e.target.value));
  });
  el("key").addEventListener("change", (e) => changeGlobal("key", Number(e.target.value)));
  el("scale").addEventListener("change", (e) => changeGlobal("scale", e.target.value));
  el("swing").addEventListener("input", (e) => changeGlobal("swing", Number(e.target.value)));

  // ───────────── new, save, open, files ─────────────

  el("style").append(...Object.entries(S.STYLES).map(([id, s]) => new Option(s.name, id)), new Option("Empty track", "empty"));
  const showHint = () => (el("style").title = S.STYLES[el("style").value]?.hint ?? "Only a kick and the sounds, everything else is up to you");
  el("style").addEventListener("change", showHint);
  showHint();
  el("new").addEventListener("click", () => {
    const id = el("style").value;
    const song = id === "empty" ? S.emptySong() : S.createSong(id, undefined, { short: el("length").value === "short" });
    S.carryVocals(st.song, song);
    replaceSong(song);
    say(`${song.name}: ${song.bpm} BPM, ${E.NOTE_NAMES[song.key]} ${E.SCALES[song.scale].name}. Press Space to listen. Undo brings the track before back.`);
  });
  el("length").value = storage("trance-length") === "short" ? "short" : "full";
  el("length").addEventListener("change", (e) => storage("trance-length", e.target.value));
  el("name").addEventListener("change", (e) => {
    const name = e.target.value.trim();
    if (name) {
      checkpoint();
      st.song.name = name;
    }
    e.target.value = st.song.name;
  });

  const paintSaved = () => { el("open").disabled = el("delete").disabled = !el("saved").value; };
  async function refreshSaved() {
    const tracks = await api("/api/trance-tracks/");
    const select = el("saved"), wanted = String(st.savedId ?? select.value);
    const when = (t) => new Date(t.updated_at).toLocaleString([], { dateStyle: "short", timeStyle: "short" });
    select.replaceChildren(new Option(tracks.length ? "Choose…" : "None yet", ""), ...tracks.map((t) => new Option(`${t.name} (${when(t)})`, t.id)));
    select.value = tracks.some((t) => String(t.id) === wanted) ? wanted : "";
    paintSaved();
  }
  el("saved").addEventListener("change", paintSaved);

  async function save(copy) {
    const { song, savedId } = st;
    const body = { name: song.name, song: packSong() };
    let track = null;
    if (!copy && savedId !== null) {
      try {
        track = await api(`/api/trance-tracks/${savedId}/`, { method: "PUT", body });
      } catch (err) {
        if (err.status !== 404) throw err; // 404: deleted in the meantime, so save it as a new one
      }
    }
    track ??= await api("/api/trance-tracks/", { method: "POST", body });
    if (st.song === song) st.savedId = track.id; // unless another track was opened while saving
    el("save-copy").hidden = st.savedId === null;
    saveDraft();
    say(`Saved “${track.name}”.`);
    await refreshSaved();
  }
  el("save").addEventListener("click", () => save(false).catch(tell("Could not save")));
  el("save-copy").addEventListener("click", () => save(true).catch(tell("Could not save")));
  el("open").addEventListener("click", async () => {
    try {
      const track = await api(`/api/trance-tracks/${el("saved").value}/`);
      replaceSong(unpackSong(track.song), track.id);
      say(`Opened “${track.name}”.`);
    } catch (err) {
      tell("Could not open the track")(err);
    }
  });
  el("delete").addEventListener("click", async () => {
    const id = el("saved").value;
    if (!confirm(`Delete “${el("saved").selectedOptions[0].textContent}” from the server?`)) return;
    try {
      await api(`/api/trance-tracks/${id}/`, { method: "DELETE" });
      if (String(st.savedId) === id) {
        st.savedId = null;
        el("save-copy").hidden = true;
        saveDraft();
      }
      say("Deleted from the server. The track you have open stays open.");
      await refreshSaved();
    } catch (err) {
      tell("Could not delete")(err);
    }
  });

  const safe = (name) => name.replace(/[\\/:*?"<>|]+/g, "-");
  el("file-save").addEventListener("click", () =>
    downloadBlob(new Blob([JSON.stringify(packSong())], { type: "application/json" }), `${safe(st.song.name)}.trance.json`));
  el("file-open").addEventListener("change", async (e) => {
    const [file] = e.target.files;
    if (!file) return;
    try {
      const raw = JSON.parse(await file.text().then((text) => text || "null"));
      replaceSong(unpackSong(raw));
      say(`Opened ${file.name}.`);
    } catch (err) {
      tell(`Could not open ${file.name}`)(err instanceof SyntaxError ? new Error("this is not a Trance studio track.") : err);
    }
    e.target.value = ""; // the same file can be chosen again
  });

  // ───────────── export ─────────────

  function finishExport() {
    st.worker?.terminate();
    st.worker = null;
    el("export").textContent = "Export";
  }
  function startExport() {
    const what = el("export-what").value, part = what === "section", at = starts();
    const label = safe(part ? `${st.song.name} - ${section().name}` : st.song.name);
    const done = part ? `“${section().name}”` : what === "stems" ? "one WAV file per channel" : "the whole track";
    st.worker = new Worker(panel.dataset.render);
    el("export").textContent = "Cancel";
    say("Rendering… 0%", { busy: true });
    st.worker.onerror = (e) => {
      finishExport();
      say(`Export failed: ${e.message || "the renderer could not start"}`, { error: true });
    };
    st.worker.onmessage = ({ data }) => {
      if (data.progress !== undefined) {
        say(`Rendering… ${Math.round(data.progress * 100)}%`, { busy: true });
        return;
      }
      finishExport();
      if (data.error) say(`Export failed: ${data.error}`, { error: true });
      else if (what === "studio") {
        addFiles([new File([data.blob], `${label}.wav`, { type: "audio/wav" })]);
        say("The track is open in the Audio studio.");
        location.hash = "#/audio";
      } else {
        downloadBlob(data.blob, what === "stems" ? `${label} stems.zip` : `${label}.wav`);
        say(`Exported ${done} (${(data.blob.size / 1e6).toFixed(1)} MB).`);
      }
    };
    st.worker.postMessage({
      song: st.song, samples: samples(), sampleRate: RATE, stems: what === "stems",
      exact: st.song.exact && !part && what !== "stems",
      from: part ? at[st.sec] : 0, to: part ? at[st.sec + 1] : at[at.length - 1],
    });
  }
  el("export").addEventListener("click", () => {
    if (!st.worker) startExport();
    else {
      finishExport();
      say("Export cancelled.");
    }
  });

  // ───────────── transport, keys, start ─────────────

  const togglePlay = () => (st.playing ? stop() : play());
  el("play").addEventListener("click", togglePlay);
  el("loop").addEventListener("click", () => setLoop(!st.loop));
  el("undo").addEventListener("click", undo);
  el("redo").addEventListener("click", redo);

  document.addEventListener("keydown", (e) => {
    const t = e.target, key = e.key.toLowerCase();
    if (panel.hidden || !st.ready || e.altKey) return;
    if (t.closest?.("select, textarea, dialog") || (t.tagName === "INPUT" && t.type !== "range")) return;
    if (e.ctrlKey || e.metaKey) {
      if (key === "z" && !e.shiftKey) undo();
      else if (key === "y" || key === "z") redo();
      else return;
    } else if (e.code === "Space") { // also on a focused button of the studio, where Enter presses it
      if (t.closest?.(".sidebar, .module-head a")) return;
      if (!e.repeat) togglePlay();
    } else if (key === "l") setLoop(!st.loop);
    else if (key === "m") toggleChannel(st.ch, "mute");
    else if (key === "s") toggleChannel(st.ch, "solo");
    else return;
    e.preventDefault();
  });
  // Firefox presses a focused button when Space is released.
  panel.addEventListener("keyup", (e) => { if (e.code === "Space" && e.target.closest("button")) e.preventDefault(); });

  /** First visit to the tab. */
  function start() {
    st.ready = true;
    const plural = (n) => (n === 1 ? "1 bar" : `${n} bars`);
    el("key").append(...E.NOTE_NAMES.map((name, i) => new Option(name, i)));
    el("scale").append(...Object.entries(E.SCALES).map(([id, s]) => new Option(s.name, id)));
    el("bars").append(...S.BARS.map((n) => new Option(plural(n), n)));
    el("section-bars").append(...S.SECTION_BARS.map((n) => new Option(plural(n), n)));
    let song = null, savedId = null;
    try {
      const draft = JSON.parse(storage("trance-draft") ?? "null");
      if (draft) {
        song = S.normalizeSong(draft.song);
        savedId = draft.savedId ?? null;
      }
    } catch { /* unreadable draft: start with a new track */ }
    setBrush("select");
    load(song ?? S.createSong("goa"), savedId);
    restoreTakes();
    refreshSaved().catch(tell("Could not list the saved tracks"));
    new ResizeObserver(() => { if (DEF[st.ch].kind !== "hits") renderRoll(); }).observe(el("roll-scroll"));
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change", renderEditor);
    addEventListener("pagehide", saveDraft);
  }
  const show = () => (st.ready ? renderEditor() : start());
  document.addEventListener("tabshown", (e) => e.detail === "trance" && show());
  if (!panel.hidden) show();
})();
