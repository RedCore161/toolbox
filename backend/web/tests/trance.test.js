"use strict";
// Tests for the Trance studio's sound engine and song generator. No packages needed: node --test backend/web/tests/
const { test } = require("node:test");
const assert = require("node:assert/strict");
const E = require("../static/web/trance-engine.js");
const S = require("../static/web/trance-songs.js");
const V = require("../static/web/trance-voice.js");

const RATE = 44100;

/** A song of one section in which only `id` plays, with these notes. */
function solo(id, notes, { bars = 1, sectionBars = 1, params = {}, strip = {}, f = 0 } = {}) {
  const song = S.emptySong();
  Object.assign(song.channels[id], { volume: 1, pan: 0, delay: 0, reverb: 0, duck: 0, ...strip });
  Object.assign(song.channels[id].params, params);
  song.channels[id].patterns[0] = { bars, notes };
  song.sections = [{ id: 1, name: "x", bars: sectionBars, cells: { [id]: { p: 0, f } } }];
  song.key = 4; // E: the bass root is MIDI note 28
  song.bpm = 150; // a step is exactly 4410 samples
  return song;
}

function render(song, seconds, setup = () => {}) {
  const engine = new E.Engine(RATE);
  engine.setSong(song);
  setup(engine);
  engine.play(0);
  const n = Math.round(seconds * RATE), left = new Float32Array(n), right = new Float32Array(n);
  engine.process(left, right, n);
  return { left, right, engine };
}

const peak = (x, from = 0, to = x.length) => x.subarray(from, to).reduce((m, v) => Math.max(m, Math.abs(v)), 0);
const rms = (x, from = 0, to = x.length) => Math.sqrt(x.subarray(from, to).reduce((sum, v) => sum + v * v, 0) / (to - from));

/** Fundamental frequency by autocorrelation, looking around `near` Hz. */
function pitch(x, near) {
  const size = 8192, lo = Math.floor(RATE / (near * 1.3)), hi = Math.ceil(RATE / (near / 1.3));
  const corr = (lag) => { let sum = 0; for (let i = 0; i < size; i++) sum += x[i] * x[i + lag]; return sum; };
  let best = lo;
  for (let lag = lo; lag <= hi; lag++) if (corr(lag) > corr(best)) best = lag;
  const [a, b, c] = [corr(best - 1), corr(best), corr(best + 1)];
  return RATE / (best + (a - c) / (2 * (a - 2 * b + c)));
}
const cents = (a, b) => 1200 * Math.log2(a / b);

test("degrees follow the scale, over octaves and below the root", () => {
  const song = { key: 4, scale: "phrygian" }; // E
  assert.equal(E.rootMidi(4), 28);
  assert.deepEqual([0, 1, 2, 6, 7, -1, -7].map((d) => E.degreeMidi(song, d)), [28, 29, 31, 38, 40, 26, 16]);
  for (let key = 0; key < 12; key++) {
    assert.ok(E.rootMidi(key) >= 27 && E.rootMidi(key) <= 38);
    assert.equal(E.rootMidi(key) % 12, key);
  }
});

test("bass and lead play in tune", () => {
  const params = { sub: 0, env: 0, cutoff: 2000, res: 0, drive: 0, gate: 1 };
  const bass = render(solo("bass", [{ s: 0, d: 0, l: 16, v: 0.8, g: 0 }], { params }), 1);
  const want = E.midiHz(28);
  assert.ok(Math.abs(cents(pitch(bass.left.subarray(8000), want), want)) < 5);

  const lead = render(solo("lead", [{ s: 0, d: 0, l: 16, v: 0.8, g: 0 }], { params: { detune: 0, env: 0, res: 0, cutoff: 3000, lfo: 0, drive: 0 } }), 1);
  assert.ok(Math.abs(cents(pitch(lead.left.subarray(8000), want * 8), want * 8)) < 8);
});

test("a slide glides to the new note without a gap", () => {
  const notes = (g) => [{ s: 0, d: 0, l: 4, v: 0.8, g: 0 }, { s: 4, d: 7, l: 8, v: 0.8, g }];
  const params = { gate: 0.5, env: 0, cutoff: 3000, res: 0, glide: 0.05 };
  const at = 4 * 4410; // where the second note begins
  const quiet = (g) => rms(render(solo("acid", notes(g), { params }), 1).left, at - 700, at - 100);
  assert.ok(quiet(1) > 20 * quiet(0));
  const { left } = render(solo("acid", notes(1), { params }), 1);
  const want = E.midiHz(28 + 24);
  assert.ok(Math.abs(cents(pitch(left.subarray(at + 12000), want), want)) < 5);
});

test("the kick falls on the beats, to the sample", () => {
  const song = solo("kick", [0, 4, 8, 12].map((s) => ({ s, d: 0, l: 1, v: 1, g: 0 })), { params: { decay: 0.1 } });
  const { left, engine } = render(song, 1.6);
  for (const beat of [0, 1, 2, 3]) {
    const at = beat * 4 * 4410 + engine.latency;
    if (beat) assert.ok(peak(left, at - 400, at) < 0.01, `silence before beat ${beat}`);
    assert.ok(peak(left, at, at + 400) > 0.2, `beat ${beat}`);
  }
});

test("swing delays only every second sixteenth", () => {
  const song = solo("hat", [0, 1, 2].map((s) => ({ s, d: 0, l: 1, v: 1, g: 0 })), { params: { decay: 0.02 } });
  song.swing = 0.4;
  const { left, engine } = render(song, 0.5);
  const at = 4410 * 1.2 + engine.latency;
  assert.ok(peak(left, at - 300, at) < 0.02);
  assert.ok(peak(left, at, at + 300) > 0.1);
  assert.ok(peak(left, 2 * 4410 + engine.latency, 2 * 4410 + engine.latency + 300) > 0.1);
});

test("the sidechain ducks other channels, and a muted kick does not", () => {
  const song = solo("pad", [{ s: 0, d: 0, l: 16, v: 0.8, g: 0 }], { strip: { duck: 1 }, params: { attack: 0.001, lfo: 0, gate: 0 } });
  song.channels.kick.patterns[0] = { bars: 1, notes: [{ s: 8, d: 0, l: 1, v: 1, g: 0 }] };
  song.channels.kick.volume = 0; // only its effect on the pad
  song.sections[0].cells.kick = { p: 0, f: 0 };
  const level = (mute) => {
    song.channels.kick.mute = mute;
    const { left } = render(song, 1.2);
    return rms(left, 8 * 4410 + 200, 8 * 4410 + 1500) / rms(left, 6 * 4410, 8 * 4410);
  };
  assert.ok(level(false) < 0.3);
  assert.ok(level(true) > 0.6);
});

test("a filter move opens over the whole section", () => {
  const notes = Array.from({ length: 16 }, (_, s) => ({ s, d: 0, l: 1, v: 0.8, g: 0 }));
  const params = { env: 0, cutoff: 4000, res: 0, drive: 0 };
  const { left } = render(solo("acid", notes, { sectionBars: 4, params, f: 1 }), 6.4);
  const quarter = (i) => rms(left, i * 70560, (i + 1) * 70560);
  assert.ok(quarter(0) < quarter(1) && quarter(1) < quarter(3));
});

test("loop, jump and end", () => {
  const song = S.emptySong();
  song.bpm = 200;
  song.sections = [1, 2, 3].map((id) => ({ id, name: `${id}`, bars: 2, cells: {} }));
  const engine = new E.Engine(RATE);
  engine.setSong(song);
  const l = new Float32Array(RATE), r = new Float32Array(RATE);
  const run = (seconds) => { for (let i = 0; i < seconds * 10; i++) engine.process(l, r, RATE / 10); };
  engine.play(0);
  run(1.3); // bar 2
  engine.jump(64);
  run(1.3);
  assert.equal(engine.sectionAt(engine.now), 2, "jumped at the bar line");
  run(3);
  assert.equal(engine.status().ended, true);
  assert.equal(engine.playing, false);

  engine.loopId = 2;
  engine.play(32);
  run(7);
  assert.equal(engine.sectionAt(engine.now), 1, "stays in the loop");
  engine.setSections([{ id: 9, name: "new", bars: 4, cells: {} }, ...song.sections]);
  run(1);
  assert.equal(engine.sectionAt(engine.now), 2, "follows its section when others move");
});

test("chords that are already sounding are heard when playback starts later", () => {
  const song = solo("pad", [{ s: 0, d: 0, l: 32, v: 0.8, g: 0 }], { bars: 2, sectionBars: 2, params: { attack: 0.01 } });
  const { left } = render(song, 0.5, (engine) => { engine.play = (() => { const { play } = E.Engine.prototype; return () => play.call(engine, 16); })(); });
  assert.ok(rms(left, 11025) > 0.01);
});

for (const id of Object.keys(S.STYLES)) {
  test(`${id}: the loudest part stays under the ceiling and has every channel`, () => {
    const song = S.createSong(id, 7);
    const best = song.sections.reduce((a, b) => (Object.keys(b.cells).length > Object.keys(a.cells).length ? b : a));
    song.sections = [{ ...best, bars: 4 }];
    song.mix.volume = 1.5;
    const { left, right, engine } = render(song, 5);
    assert.ok(left.every(Number.isFinite) && right.every(Number.isFinite));
    assert.ok(Math.max(peak(left), peak(right)) <= 0.9661);
    assert.ok(rms(left) > 0.1);
    engine.status();
    for (const [name, cell] of Object.entries(best.cells)) assert.ok(song.channels[name].patterns[cell.p].notes.length, name);
  });
}

test("every generated song is valid as it is", () => {
  for (const id of Object.keys(S.STYLES)) {
    for (let seed = 0; seed < 60; seed++) {
      const song = S.createSong(id, seed);
      assert.deepEqual(S.normalizeSong(JSON.parse(JSON.stringify(song))), song, `${id} ${seed}`);
      assert.deepEqual(S.createSong(id, seed), song, "same seed, same song");
      const short = S.createSong(id, seed, { short: true });
      assert.deepEqual(S.normalizeSong(structuredClone(short)), short, `${id} ${seed} short`);
      assert.equal((short.sections.reduce((sum, s) => sum + s.bars, 0) * 240) / short.bpm, 30, "exactly 30 seconds");
    }
  }
  assert.deepEqual(S.normalizeSong(S.emptySong()), S.emptySong());
});

test("each plan has one entry per section, and presets only known parameters", () => {
  for (const [id, style] of Object.entries(S.STYLES)) {
    const check = (plan, sections, ch) => {
      const row = plan[ch].trim().split(/\s+/);
      assert.equal(row.length, sections.split(", ").length, `${id} ${ch}`);
      assert.ok(row.every((t) => /^(\.|[A-D][<>]?)$/.test(t)), `${id} ${ch}`);
    };
    for (const { id: ch } of E.CHANNELS.filter((c) => c.kind !== "vocal")) {
      check(style.plan, style.sections, ch);
      check({ ...S.SHORT.plan, ...style.short }, S.SHORT.slow.sections, ch);
      assert.ok(S.PRESETS[ch][style.sounds[ch]], `${id} ${ch} ${style.sounds[ch]}`);
    }
  }
  for (const def of E.CHANNELS) {
    const known = E.PARAMS[def.type];
    for (const [name, preset] of Object.entries(S.PRESETS[def.id])) {
      assert.deepEqual(Object.keys(preset).sort(), known.map((p) => p[0]).sort(), `${def.id} ${name}`);
      for (const [key, , lo, hi] of known) assert.ok(preset[key] >= lo && preset[key] <= hi, `${def.id} ${name} ${key}`);
    }
  }
});

test("damaged files are repaired or refused", () => {
  for (const bad of [null, 5, "x", [], {}, { channels: {} }, { channels: null, sections: [] }, { version: 2, channels: {}, sections: [] }]) {
    assert.throws(() => S.normalizeSong(bad), Error);
  }
  const song = S.normalizeSong({
    name: 7, bpm: "fast", key: 99, scale: "none", swing: NaN, prog: "x", mix: { feedback: 5 },
    channels: {
      kick: { volume: -3, params: { decay: 1e9 }, patterns: [{ bars: 3, notes: [null, { s: "1" }, { s: 2, v: 9 }, { s: 500 }] }] },
      acid: { patterns: [{ bars: 1, notes: [{ s: 3, d: 50, l: 99 }, { s: 3, d: 1 }] }] },
    },
    sections: [null, { bars: 5, cells: { kick: { p: 9 }, acid: { p: 0, f: 7 }, nothing: { p: 0 } } }],
  });
  assert.equal(song.bpm, 142);
  assert.equal(song.key, 11);
  assert.equal(song.mix.feedback, 0.9);
  assert.equal(song.channels.kick.volume, 0);
  assert.deepEqual(song.channels.kick.patterns[0].notes, [{ s: 2, d: 0, l: 1, v: 1, g: 0 }]);
  assert.deepEqual(song.channels.acid.patterns[0].notes, [{ s: 3, d: 1, l: 1, v: 0.8, g: 0 }], "one note at a time");
  assert.deepEqual(song.sections[0].cells, { acid: { p: 0, f: 1 } });
  render(song, 0.2);
});

// ───────────── vocals ─────────────

/** A vowel-like test voice: pulses through two resonances, with a pause and some hiss. */
function voice(hz, seconds = 1) {
  const x = new Float32Array(V.RATE * seconds);
  const make = (f, bw) => { const r = Math.exp((-Math.PI * bw) / V.RATE); let a = 0, b = 0; return (v) => { const y = v + 2 * r * Math.cos((2 * Math.PI * f) / V.RATE) * a - r * r * b; b = a; a = y; return y; }; };
  const f1 = make(700, 90), f2 = make(1200, 110);
  let phase = 0;
  for (let i = 0; i < x.length; i++) {
    phase += hz / V.RATE;
    const pulse = phase >= 1 ? 1 : 0;
    phase %= 1;
    x[i] = f2(f1(pulse)) * 0.02;
  }
  return x;
}
const middlePitch = (x) => { const t = V.pitchTrack(x).filter(Boolean).sort((a, b) => a - b); return t[t.length >> 1]; };

test("recordings are trimmed and levelled", () => {
  const spoken = voice(120, 1), x = new Float32Array(V.RATE * 3);
  spoken.forEach((v, i) => (x[V.RATE + i] = v * 0.05));
  const y = V.prepare(x);
  assert.ok(y.length > V.RATE && y.length < V.RATE * 1.15, `${y.length / V.RATE} s`);
  assert.ok(Math.abs(rms(y) - 0.16) < 0.04);
  assert.ok(peak(y) < 1);
  assert.throws(() => V.prepare(new Float32Array(V.RATE)), /silent/);
  assert.ok(V.prepare(voice(120, 15)).length <= V.RATE * V.MAX_SECONDS);
});

test("voices land on their pitch and keep their length", () => {
  const low = V.prepare(voice(118)), high = V.prepare(voice(215));
  const near = (x, hz) => assert.ok(Math.abs(cents(middlePitch(x), hz)) < 40, `${middlePitch(x)} instead of ${hz}`);
  near(low, 118);
  near(V.shape(low, { voice: "woman" }), 210);
  near(V.shape(high, { voice: "woman" }), 215); // already there
  near(V.shape(high, { voice: "man" }), 112);
  near(V.shape(low, { voice: "original", pitch: 7 }), 118 * 2 ** (7 / 12));
  near(V.shape(low, { voice: "robot" }, { rootHz: 98 }), 98);
  near(V.shape(low, { voice: "tuned" }, { scaleHz: [98, 110, 130.8, 146.8] }), 110);
  assert.ok(V.pitchTrack(V.shape(low, { voice: "whisper" })).filter(Boolean).length < 40, "a whisper has no pitch");
  assert.equal(V.shape(low, { voice: "woman" }).length, low.length);
  assert.ok(Math.abs(V.shape(low, { speed: 0.5 }).length - 2 * low.length) < 2);
  near(V.shape(low, { speed: 0.5 }), 118);
});

test("recordings survive saving", () => {
  const x = V.prepare(voice(150)), y = V.decode(V.encode(x));
  assert.equal(y.length, x.length);
  assert.ok(x.every((v, i) => Math.abs(v - y[i]) < 1e-4));
});

const TAKE = { name: "a", take: "k1", voice: "original", pitch: 0, size: 1, speed: 1, seconds: 1.5 };

test("the echo repeats the voice in time and then dies away", () => {
  const song = solo("vocal", [{ s: 0, d: 0, l: 1, v: 1, g: 0 }], { bars: 4, sectionBars: 4, params: { echo: 1, echoTime: 4, repeats: 0.5, room: 0 } });
  const samples = [{ data: Float32Array.from({ length: 3200 }, (_, i) => 0.5 * Math.sin(i / 5)), rate: 32000 }];
  const { left, right, engine } = render(song, 6.4, (e) => e.setSamples(samples));
  const at = (step) => Math.max(...[left, right].map((x) => peak(x, step * 4410 + 300, step * 4410 + 4000)));
  assert.ok(at(0) > 0.2);
  assert.ok(at(2) < 0.01, "silence between the repeats");
  assert.ok(at(4) > 0.05 && at(8) > 0.02 && at(4) > at(8) && at(8) > at(12));
  engine.process(new Float32Array(RATE * 6), new Float32Array(RATE * 6), RATE * 6);
  assert.equal(engine.byId.vocal.sounding, false, "stops computing when it is over");
});

test("other instruments make room for the voice", () => {
  const song = solo("vocal", [{ s: 8, d: 0, l: 8, v: 1, g: 0 }], { params: { echo: 0, room: 1 } });
  song.channels.pad.patterns[0] = { bars: 1, notes: [{ s: 0, d: 0, l: 16, v: 0.8, g: 0 }] };
  Object.assign(song.channels.pad, { duck: 0, delay: 0, reverb: 0 });
  Object.assign(song.channels.pad.params, { attack: 0.001, lfo: 0, gate: 0 });
  song.sections[0].cells.pad = { p: 0, f: 0 };
  const samples = [{ data: new Float32Array(32000).fill(0).map((_, i) => 0.5 * Math.sin(i / 5)), rate: 32000 }];
  const { left } = render(song, 1.6, (e) => { e.setSamples(samples); e.only = "pad"; e.updateAudible(); });
  assert.ok(rms(left, 11 * 4410, 14 * 4410) < 0.2 * rms(left, 4 * 4410, 8 * 4410));
});

test("vocals go into quiet parts, before and onto the drop", () => {
  for (const short of [true, false]) {
    for (const id of Object.keys(S.STYLES)) {
      const song = S.createSong(id, 3, { short });
      song.vocals = [{ ...TAKE }, { ...TAKE, take: "k2", seconds: 0.8 }];
      const bass = (s) => Boolean(s?.cells.bass);
      for (const place of Object.keys(S.PLACES)) assert.ok(S.placeVocals(song, place, [0]).length, `${id} ${place}`);
      assert.deepEqual(S.vocalPlaces(song), { quiet: [0], build: [0], drop: [0] });
      song.sections.forEach((s, i, all) => {
        const p = s.cells.vocal?.p;
        if (p === 0) assert.ok(!bass(s) && !s.cells.kick, `${id} quiet`);
        if (p === 1) assert.ok(!bass(s) && bass(all[i + 1]), `${id} build`);
        if (p === 2) assert.ok(bass(s) && !bass(all[i - 1]), `${id} drop`);
      });
      const [quiet, build, drop] = song.channels.vocal.patterns;
      assert.ok([quiet, build, drop].every((x) => x.notes[0].l === S.vocalSteps(song, 0)), `${id}: nothing is cut off`);
      const [n] = build.notes, end = build.bars * 16 - (n.s + n.l);
      assert.ok(end >= 0 && end < 4, "ends with the section");
      assert.equal(drop.notes[0].s, 0);

      S.placeVocals(song, "build", [0, 1]);
      assert.deepEqual(song.channels.vocal.patterns[1].notes.map((x) => x.d), [0, 1]);
      const next = S.createSong(id, 9, { short });
      S.carryVocals(song, next);
      assert.deepEqual(S.vocalPlaces(next), { quiet: [0], build: [0, 1], drop: [0] }, "a new track keeps them");
      assert.deepEqual(S.normalizeSong(structuredClone(next)), next);

      S.removeVocal(song, 0);
      assert.deepEqual(S.vocalPlaces(song), { quiet: [], build: [0], drop: [] });
      S.placeVocals(song, "build", []);
      assert.ok(song.sections.every((s) => !s.cells.vocal));
    }
  }
});

test("a slower recording still ends right before the drop", () => {
  const song = S.createSong("goa", 3, { short: true });
  song.vocals = [{ ...TAKE, seconds: 1 }];
  S.placeVocals(song, "build", [0]);
  S.placeVocals(song, "drop", [0]);
  const { patterns } = song.channels.vocal, before = S.vocalSteps(song, 0);
  patterns[3] = { bars: 4, notes: [{ s: 0, d: 0, l: 2, v: 1, g: 0 }, { s: 16, d: 0, l: before, v: 1, g: 0 }] };
  S.keepingPlaces(song, () => (song.vocals[0].seconds = 2));
  const now = S.vocalSteps(song, 0), [, build, drop] = song.channels.vocal.patterns.map((p) => p.notes[0]);
  assert.equal(build.l, now);
  assert.ok(32 - (build.s + build.l) >= 0 && 32 - (build.s + build.l) < 4);
  assert.deepEqual([drop.s, drop.l], [0, now]);
  assert.deepEqual(patterns[3].notes.map((n) => n.l), [2, now], "chops stay chops");
  patterns[2].notes[0].s = 8;
  S.keepingPlaces(song, () => (song.bpm = 120));
  assert.deepEqual([patterns[2].notes[0].s, patterns[2].notes[0].l], [8, 16], "edited by hand: only the length follows");
});
