"use strict";
// Trance studio, musical knowledge: sound presets, styles, pattern generators and the song format.
// Runs in the page and in Node (web/tests). Uses trance-engine.js and trance-voice.js; no DOM.
//
// A song: { version, name, style, seed, prog, bpm, swing, key (0 = C), scale, mix: {...},
//   channels: { kick: { volume, pan, delay, reverb, duck, mute, solo, params: {...}, patterns: [4 patterns] }, ... },
//   sections: [{ id, name, bars, cells: { kick: { p: 0-3 (pattern), f: 0 | 1 | -1 (filter opens / closes) } } }],
//   exact: true = exports end with the last bar, vocals: [{ name, take (key of the recording, see
//   trance.js), voice, pitch, size, speed (see trance-voice.js), seconds }] }
// A pattern: { bars: 1 | 2 | 4 | 8, notes: [{ s (step), d (scale degree), l (steps), v (0-1), g (1 = slide) }] }

(function (root) {
  const node = typeof module !== "undefined" && module.exports;
  const E = node ? require("./trance-engine.js") : root.TranceEngine;
  const V = node ? require("./trance-voice.js") : root.TranceVoice;
  const PATTERNS = 4;
  const MAX_VOCALS = 6;
  const BARS = [1, 2, 4, 8, 16]; // lengths a pattern can have
  const SECTION_BARS = [1, 2, 4, 8, 16, 32];
  const DEGREES = { notes: [-7, 14], fx: [0, E.FX_KINDS.length - 1], vocal: [0, MAX_VOCALS - 1], hits: [0, 0] };

  // ───────────── sounds ─────────────

  const PRESETS = {
    kick: {
      "Psy punch": { tune: 0, punch: 0.75, decay: 0.22, click: 0.4, drive: 0.35 },
      "Goa round": { tune: 0, punch: 0.5, decay: 0.27, click: 0.2, drive: 0.25 },
      "Trance long": { tune: 0, punch: 0.6, decay: 0.34, click: 0.3, drive: 0.4 },
      "909 hard": { tune: 2, punch: 0.45, decay: 0.26, click: 0.6, drive: 0.6 },
    },
    clap: {
      "Clap": { tone: 1500, decay: 0.16, body: 0.05, width: 0.6 },
      "Snare": { tone: 2400, decay: 0.14, body: 0.6, width: 0.4 },
      "Big clap": { tone: 1150, decay: 0.32, body: 0.15, width: 0.9 },
      "Tick": { tone: 3800, decay: 0.05, body: 0, width: 0.3 },
    },
    hat: {
      "Tight": { tone: 9000, decay: 0.03, metal: 0.3 },
      "Metal": { tone: 7500, decay: 0.05, metal: 0.8 },
      "Shaker": { tone: 5200, decay: 0.07, metal: 0 },
    },
    ohat: {
      "Offbeat": { tone: 7500, decay: 0.2, metal: 0.45 },
      "Short": { tone: 8500, decay: 0.1, metal: 0.3 },
      "Ride": { tone: 6000, decay: 0.42, metal: 0.85 },
    },
    perc: {
      "Tom": { sweep: 0.45, decay: 0.18, fm: 0.05, noise: 0.05 },
      "Conga": { sweep: 0.2, decay: 0.12, fm: 0.15, noise: 0.1 },
      "Bell": { sweep: 0, decay: 0.35, fm: 0.8, noise: 0 },
      "Blip": { sweep: 0.8, decay: 0.06, fm: 0.3, noise: 0 },
    },
    bass: {
      "Rolling psy": { wave: 0, sub: 0.35, cutoff: 130, res: 0.22, env: 0.6, decay: 0.09, accent: 0.3, gate: 0.72, glide: 0.03, drive: 0.35 },
      "Goa saw": { wave: 0, sub: 0.25, cutoff: 190, res: 0.4, env: 0.55, decay: 0.12, accent: 0.4, gate: 0.7, glide: 0.04, drive: 0.4 },
      "Trance offbeat": { wave: 0.25, sub: 0.5, cutoff: 260, res: 0.2, env: 0.5, decay: 0.2, accent: 0.3, gate: 0.85, glide: 0.04, drive: 0.3 },
      "Dark sub": { wave: 0.7, sub: 0.4, cutoff: 110, res: 0.15, env: 0.35, decay: 0.12, accent: 0.2, gate: 0.8, glide: 0.05, drive: 0.2 },
      "Rubber": { wave: 0.6, sub: 0.3, cutoff: 150, res: 0.65, env: 0.6, decay: 0.16, accent: 0.5, gate: 0.75, glide: 0.06, drive: 0.3 },
    },
    acid: {
      "Squelch": { wave: 0, sub: 0, cutoff: 260, res: 0.86, env: 0.62, decay: 0.22, accent: 0.7, gate: 0.6, glide: 0.06, drive: 0.4 },
      "Screamer": { wave: 0, sub: 0, cutoff: 420, res: 0.95, env: 0.68, decay: 0.3, accent: 0.9, gate: 0.65, glide: 0.07, drive: 0.75 },
      "Hollow square": { wave: 1, sub: 0, cutoff: 320, res: 0.82, env: 0.55, decay: 0.18, accent: 0.6, gate: 0.55, glide: 0.06, drive: 0.3 },
      "Deep bubble": { wave: 0.4, sub: 0.1, cutoff: 170, res: 0.78, env: 0.45, decay: 0.12, accent: 0.5, gate: 0.5, glide: 0.05, drive: 0.2 },
    },
    lead: {
      "Goa lead": { octave: 0, wave: 0.3, detune: 0.3, cutoff: 1300, res: 0.62, env: 0.42, attack: 0.002, decay: 0.22, sustain: 0.45, release: 0.12, lfo: 0.35, lfoRate: 64, gate: 0, drive: 0.4 },
      "Supersaw": { octave: 0, wave: 0, detune: 0.72, cutoff: 7500, res: 0.1, env: 0.2, attack: 0.004, decay: 0.6, sustain: 0.75, release: 0.3, lfo: 0, lfoRate: 16, gate: 0, drive: 0.15 },
      "Razor": { octave: 0, wave: 0, detune: 0.18, cutoff: 900, res: 0.8, env: 0.6, attack: 0.002, decay: 0.16, sustain: 0.3, release: 0.1, lfo: 0.45, lfoRate: 32, gate: 0, drive: 0.7 },
      "Flute-like": { octave: 0, wave: 1, detune: 0.12, cutoff: 1500, res: 0.15, env: 0.15, attack: 0.02, decay: 0.4, sustain: 0.7, release: 0.25, lfo: 0.1, lfoRate: 8, gate: 0, drive: 0 },
    },
    arp: {
      "Pluck": { octave: 0, wave: 0, detune: 0.4, cutoff: 700, res: 0.35, env: 0.62, attack: 0.001, decay: 0.14, sustain: 0, release: 0.12, lfo: 0.3, lfoRate: 128, gate: 0, drive: 0.15 },
      "Glass": { octave: 1, wave: 1, detune: 0.2, cutoff: 1400, res: 0.5, env: 0.4, attack: 0.001, decay: 0.2, sustain: 0, release: 0.25, lfo: 0.2, lfoRate: 64, gate: 0, drive: 0 },
      "Goa bubbles": { octave: 0, wave: 0.7, detune: 0.15, cutoff: 600, res: 0.78, env: 0.5, attack: 0.001, decay: 0.1, sustain: 0.1, release: 0.08, lfo: 0.6, lfoRate: 32, gate: 0, drive: 0.35 },
      "Bright saw": { octave: 0, wave: 0, detune: 0.55, cutoff: 2800, res: 0.2, env: 0.5, attack: 0.001, decay: 0.2, sustain: 0.25, release: 0.15, lfo: 0, lfoRate: 16, gate: 0, drive: 0.1 },
    },
    pad: {
      "Warm": { octave: 0, wave: 0.2, detune: 0.6, cutoff: 1100, res: 0.15, env: 0.05, attack: 0.5, decay: 1.5, sustain: 0.85, release: 1.2, lfo: 0.2, lfoRate: 128, gate: 0, drive: 0 },
      "Trance gate": { octave: 0, wave: 0, detune: 0.7, cutoff: 2600, res: 0.2, env: 0.05, attack: 0.02, decay: 1, sustain: 0.9, release: 0.4, lfo: 0.3, lfoRate: 128, gate: 0.95, drive: 0.1 },
      "Strings": { octave: 0, wave: 0, detune: 0.65, cutoff: 4200, res: 0.05, env: 0, attack: 0.35, decay: 1, sustain: 0.9, release: 1, lfo: 0, lfoRate: 64, gate: 0, drive: 0 },
      "Dark drone": { octave: -1, wave: 0.8, detune: 0.45, cutoff: 500, res: 0.45, env: 0, attack: 1.2, decay: 2, sustain: 1, release: 2, lfo: 0.5, lfoRate: 64, gate: 0, drive: 0.3 },
    },
    fx: {
      "Wide sweep": { tone: 1, res: 0.45, mix: 0.25, wobble: 0.15 },
      "Laser": { tone: 1.5, res: 0.75, mix: 0.7, wobble: 0.4 },
      "Alien talk": { tone: 0.8, res: 0.9, mix: 0.5, wobble: 0.8 },
    },
    vocal: {
      "Echo": { echo: 0.35, echoTime: 3, repeats: 0.5, low: 130, high: 15000, drive: 0, gate: 0, room: 0.5 },
      "Endless echo": { echo: 0.7, echoTime: 3, repeats: 0.82, low: 220, high: 9000, drive: 0, gate: 0, room: 0.5 },
      "Close and dry": { echo: 0, echoTime: 3, repeats: 0.3, low: 100, high: 15000, drive: 0.1, gate: 0, room: 0.5 },
      "Slapback": { echo: 0.5, echoTime: 1, repeats: 0.2, low: 150, high: 12000, drive: 0.1, gate: 0, room: 0.5 },
      "Telephone": { echo: 0.3, echoTime: 4, repeats: 0.45, low: 700, high: 3000, drive: 0.55, gate: 0, room: 0.5 },
      "Chopped": { echo: 0.3, echoTime: 3, repeats: 0.45, low: 180, high: 15000, drive: 0.1, gate: 1, room: 0.5 },
    },
  };

  // Mixer settings a new song starts from.
  const STRIPS = {
    kick: { volume: 0.95 },
    clap: { volume: 0.55, reverb: 0.18 },
    hat: { volume: 0.6, pan: 0.12 },
    ohat: { volume: 0.5, pan: -0.06 },
    perc: { volume: 0.42, pan: -0.25, delay: 0.15, reverb: 0.15 },
    bass: { volume: 0.85, duck: 0.7 },
    acid: { volume: 0.5, pan: 0.1, delay: 0.25, reverb: 0.1, duck: 0.25 },
    lead: { volume: 0.55, delay: 0.4, reverb: 0.25, duck: 0.3 },
    arp: { volume: 0.5, pan: -0.15, delay: 0.4, reverb: 0.25, duck: 0.35 },
    pad: { volume: 0.5, delay: 0.1, reverb: 0.45, duck: 0.65 },
    fx: { volume: 0.5, delay: 0.2, reverb: 0.4, duck: 0.2 },
    vocal: { volume: 0.9, reverb: 0.25, duck: 0.2 },
  };

  // ───────────── styles ─────────────
  // plan: one row per channel, one entry per section: "." = silent, A-D = pattern, > = filter opens, < = filter closes.
  // levels: volumes that differ from STRIPS. bass / melody choose the generators below. progs: chord roots (scale degrees) of four bars.

  const STYLES = {
    goa: {
      name: "Goa trance", hint: "Mid-90s: hypnotic 16th melodies, 303 lines, oriental scale",
      bpm: [140, 146], keys: [4, 5, 6, 7, 9], scales: ["dominant", "phrygian", "harmonic"], swing: 0,
      bass: "goa", melody: "goa", progs: [[0, 0, 0, 0], [0, 0, 1, 0], [0, 0, 6, 0]],
      mix: { delaySteps: 3, feedback: 0.5, reverbTime: 3, drive: 0.25 },
      sounds: { kick: "Goa round", clap: "Snare", hat: "Tight", ohat: "Offbeat", perc: "Conga", bass: "Goa saw", acid: "Squelch", lead: "Goa lead", arp: "Goa bubbles", pad: "Warm", fx: "Alien talk" },
      sections: "Intro 16, Groove 16, Acid 16, Rise 8, Drop 16, Lift 16, Break 16, Build 8, Peak 16, Climax 16, Outro 16",
      plan: {
        kick: "A  A  B  D  A  B  .  D  A  B  A",
        clap: ".  .  A  D  A  B  .  D  A  B  .",
        hat: ".  A  A  .  A  B  .  C> B  B  A<",
        ohat: ".  .  A  .  A  A  .  .  A  B  .",
        perc: "C> A  A  .  B  B  C  .  B  D  A",
        bass: ".  A  A  .  A  B  .  .  A  B  A<",
        acid: ".  D> A  A> B  A  D< A> B  C  D<",
        lead: ".  .  .  D  A  B  D  .  A  C  .",
        arp: ".  .  .  .  .  A> A  B> C  B  A<",
        pad: "C> .  .  A> .  A  A  B  .  A  C<",
        fx: "A  B  C  A  B  C  B  D  B  C  B",
      },
    },
    fullon: {
      name: "Full-on psytrance", hint: "Driving rolling bass, short stabs, big builds",
      bpm: [143, 148], keys: [4, 5, 6, 7], scales: ["phrygian", "dominant", "minor"], swing: 0,
      bass: "rolling", melody: "goa", progs: [[0, 0, 0, 0], [0, 0, 0, 1], [0, 0, 5, 6]],
      mix: { delaySteps: 3, feedback: 0.4, reverbTime: 2.2, drive: 0.4 },
      levels: { pad: 0.3, acid: 0.42 },
      sounds: { kick: "Psy punch", clap: "Clap", hat: "Tight", ohat: "Short", perc: "Blip", bass: "Rolling psy", acid: "Screamer", lead: "Razor", arp: "Pluck", pad: "Trance gate", fx: "Laser" },
      sections: "Intro 16, Groove 16, Story 16, Rise 8, Drop 16, Break 16, Build 8, Drop 2 16, Peak 16, Outro 16",
      plan: {
        kick: "A> A  B  D  A  .  D  A  B  A",
        clap: ".  A  A  D  A  .  D  A  B  .",
        hat: ".  A  A  .  B  .  C> B  B  A<",
        ohat: ".  .  A  .  A  .  .  A  B  .",
        perc: "C  A  B  .  B  C  .  D  D  A",
        bass: ".  A  A  .  A  .  .  B  A  A",
        acid: "D> .  D  A> .  D< A> B  C  D<",
        lead: ".  .  A> D  A  D  .  B  C  .",
        arp: ".  .  .  B> C  A  B> .  B  A<",
        pad: "C> .  .  A> .  A  B  .  A  C<",
        fx: "A  B  C  A  B  C  D  B  C  B",
      },
    },
    progressive: {
      name: "Progressive psy", hint: "Slower, deeper, lots of space and long filter moves",
      bpm: [134, 138], keys: [3, 4, 5, 6], scales: ["minor", "phrygian", "dorian"], swing: 0.12,
      bass: "gallop", melody: "sparse", progs: [[0, 0, 0, 0], [0, 0, 5, 5], [0, 0, 3, 3]],
      mix: { delaySteps: 3, feedback: 0.55, reverbTime: 3.6, drive: 0.2 },
      levels: { bass: 0.6, hat: 0.35, pad: 0.25, lead: 0.7 },
      sounds: { kick: "Psy punch", clap: "Big clap", hat: "Shaker", ohat: "Offbeat", perc: "Tom", bass: "Dark sub", acid: "Deep bubble", lead: "Flute-like", arp: "Glass", pad: "Dark drone", fx: "Wide sweep" },
      sections: "Intro 16, Groove 16, Deep 16, Lift 16, Break 16, Build 8, Drop 16, Drift 16, Outro 16",
      plan: {
        kick: "A  A  B  A  .  D  A  B  A",
        clap: ".  A  A  B  .  D  A  B  .",
        hat: ".  C  A  A  .  C> B  A  C<",
        ohat: ".  .  A  A  .  .  A  A  .",
        perc: "C  A  B  B  C  .  D  B  A",
        bass: ".  A  A  B  .  .  A  B  A<",
        acid: ".  .  D> A  D< A> A  B  D<",
        lead: ".  .  .  D  A  .  A  B  .",
        arp: ".  .  A> A  A  B> C  B  A<",
        pad: "C> C  .  A  A  B  .  A  C<",
        fx: "A  B  C  B  B  D  B  C  B",
      },
    },
    uplifting: {
      name: "Uplifting trance", hint: "Chord progression, supersaw theme, long emotional break",
      bpm: [136, 140], keys: [4, 6, 9, 11], scales: ["minor", "minor", "harmonic"], swing: 0,
      bass: "offbeat", melody: "anthem", progs: [[0, 5, 2, 6], [0, 5, 3, 4], [5, 6, 0, 0], [0, 2, 6, 5]],
      mix: { delaySteps: 3, feedback: 0.42, reverbTime: 4, drive: 0.3 },
      levels: { pad: 0.3, lead: 0.45, arp: 0.6 },
      sounds: { kick: "Trance long", clap: "Big clap", hat: "Tight", ohat: "Offbeat", perc: "Conga", bass: "Trance offbeat", acid: "Hollow square", lead: "Supersaw", arp: "Pluck", pad: "Strings", fx: "Wide sweep" },
      short: { acid: ".  .  .  .  .  .", lead: "D  .  A  D  C  .", arp: ".  B> A  A> B  ." },
      sections: "Intro 16, Groove 16, Arps 16, Break 16, Theme 16, Build 8, Anthem 16, Finale 16, Outro 16",
      plan: {
        kick: "A  A  B  .  .  D  A  B  A",
        clap: ".  A  A  .  .  D  A  B  .",
        hat: ".  A  A  .  .  C> B  B  A",
        ohat: ".  A  A  .  .  .  A  A  A<",
        perc: "A  A  B  .  .  .  B  B  A",
        bass: ".  A  A  .  .  .  A  B  A<",
        acid: ".  D> .  .  .  .  .  D  D<",
        lead: ".  .  .  D  A  A  A  C  .",
        arp: ".  .  A> A< .  B> A  B  A<",
        pad: "C> .  A> A  A  B  A  A  C<",
        fx: "A  B  A  B  .  D  B  B  B",
      },
    },
    acid: {
      name: "Acid trance", hint: "Two or three machines and a 303 that never sits still",
      bpm: [136, 142], keys: [4, 5, 7, 9], scales: ["phrygian", "minor", "hungarian"], swing: 0.08,
      bass: "offbeat", melody: "sparse", progs: [[0, 0, 0, 0], [0, 0, 6, 0]],
      mix: { delaySteps: 3, feedback: 0.5, reverbTime: 2.4, drive: 0.45 },
      levels: { kick: 0.75, acid: 0.5, lead: 0.7 },
      sounds: { kick: "909 hard", clap: "Clap", hat: "Metal", ohat: "Offbeat", perc: "Tom", bass: "Rubber", acid: "Screamer", lead: "Goa lead", arp: "Goa bubbles", pad: "Warm", fx: "Laser" },
      short: { acid: "D> A> B  D> C  .", lead: ".  .  .  .  A  .", arp: ".  .  .  .  .  ." },
      sections: "Intro 16, Acid 16, Groove 16, Rise 8, Drop 16, Break 16, Build 8, Meltdown 16, Peak 16, Outro 16",
      plan: {
        kick: "A  A  B  D  A  .  D  A  B  A",
        clap: ".  .  A  D  A  .  D  A  B  A",
        hat: ".  A  A  .  B  .  C> B  B  A<",
        ohat: ".  A  A  .  A  .  .  A  B  .",
        perc: ".  C  A  .  B  C  .  D  B  A",
        bass: ".  .  A  .  A  .  .  B  A  .",
        acid: "D> A> A  B> B  A< A> C  B  A<",
        lead: ".  .  .  .  .  D  .  .  A  .",
        arp: ".  .  .  .  C  .  B> .  C  .",
        pad: ".  .  .  A> .  A  B  .  A  .",
        fx: "A  B  C  A  B  C  D  B  C  B",
      },
    },
  };

  // The arrangement of 30-second tracks: something calm, a build, two drops with a break between them, an ending.
  // Tempo and ending are chosen so that the track lasts exactly 30 s (bars * 240 / bpm).
  const SHORT = {
    fast: { bpm: 144, sections: "Start 4, Build 2, Drop 4, Break 2, Finale 4, Ending 2" },
    slow: { bpm: 136, sections: "Start 4, Build 2, Drop 4, Break 2, Finale 4, Ending 1" },
    plan: {
      kick: ".  D  A  .  B  .",
      clap: ".  D  A  .  B  .",
      hat: "C> .  A  .  B  .",
      ohat: ".  .  A  .  A  .",
      perc: ".  .  A  .  B  .",
      bass: ".  .  A  .  B  .",
      acid: "D> A> .  .  B  .",
      lead: ".  .  A  D  C  .",
      arp: ".  B> .  A> B  .",
      pad: "A  A> .  A  A  C<",
      fx: "C  D  B  A  B  B",
    },
  };

  /** Fills and risers that fit into the two bars before a drop. */
  function shortPatterns(song) {
    const hits = (steps, v) => steps.map((s, i) => hit(s, v(i / steps.length)));
    const fx = (s, kind, l, v) => ({ s, d: E.FX_KINDS.indexOf(kind), l, v, g: 0 });
    song.channels.kick.patterns[1] = { bars: 4, notes: Array.from({ length: 15 }, (_, i) => hit(i * 4, 1)) };
    song.channels.kick.patterns[3] = { bars: 2, notes: hits([0, 4, 8, 12, 16, 18, 20, 22, 24, 26], () => 0.7) };
    song.channels.clap.patterns[3] = { bars: 2, notes: hits([0, 2, 4, 6, 8, 10, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27], (x) => 0.35 + 0.6 * x) };
    song.channels.fx.patterns[0] = { bars: 2, notes: [fx(0, "Riser", 30, 0.8), fx(20, "Reverse", 12, 0.7)] };
    song.channels.fx.patterns[3] = { bars: 2, notes: [fx(0, "Riser", 30, 1), fx(20, "Reverse", 12, 0.8)] };
  }

  // ───────────── chance ─────────────

  /** Random generator with a seed, so a song can be made again from its seed (mulberry32). */
  function random(seed) {
    let a = seed >>> 0;
    const next = () => {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = a;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
    return {
      next,
      chance: (p) => next() < p,
      int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)),
      pick: (list) => list[Math.floor(next() * list.length)],
    };
  }

  const clamp = (x, lo, hi) => Math.min(hi, Math.max(lo, x));
  /** Moves a degree by octaves into lo..lo+6 or further up to hi. */
  function fold(d, lo, hi) {
    while (d > hi) d -= 7;
    while (d < lo) d += 7;
    return d;
  }
  const hit = (s, v = 0.8) => ({ s, d: 0, l: 1, v, g: 0 });
  const note = (s, d, l = 1, v = 0.8, g = 0) => ({ s, d: clamp(d, ...DEGREES.notes), l, v, g });
  const eachBar = (bars, fn) => Array.from({ length: bars }, (_, b) => fn(b, b * 16)).flat();

  // ───────────── pattern generators ─────────────
  // Each takes (r: random, style, prog) and returns the four patterns A-D of its channel. By convention A is the
  // main idea, B its variation, C and D have the jobs the arrangement plans above give them.

  const GENERATORS = {
    kick() {
      const four = [0, 4, 8, 12];
      return [
        { bars: 1, notes: four.map((s) => hit(s, 1)) },
        // B: the last beat drops out before the next phrase.
        { bars: 8, notes: eachBar(8, (b, o) => (b === 7 ? [0, 4, 8] : four).map((s) => hit(o + s, 1))) },
        { bars: 4, notes: [hit(0, 1), hit(32, 0.8), hit(60, 0.6)] },
        // D, for builds: quarters, eighths, then silence in front of the drop.
        { bars: 8, notes: eachBar(8, (b, o) => (b < 4 ? four : b < 6 ? [0, 2, 4, 6, 8, 10, 12, 14] : []).map((s) => hit(o + s, b < 4 ? 0.8 : 0.6))) },
      ];
    },

    clap(r) {
      const ghost = r.pick([7, 9, 15]);
      const roll = eachBar(8, (b, o) => {
        const every = b < 4 ? 4 : b < 6 ? 2 : 1;
        const steps = [];
        for (let s = 0; s < (b === 7 ? 12 : 16); s += every) steps.push(hit(o + s, 0.3 + (0.7 * (o + s)) / 124));
        return steps;
      });
      return [
        { bars: 1, notes: [hit(4, 0.9), hit(12, 0.9)] },
        { bars: 4, notes: eachBar(4, (b, o) => [hit(o + 4, 0.9), hit(o + 12, 0.9), ...(b % 2 ? [hit(o + ghost, 0.4)] : []), ...(b === 3 ? [hit(o + 14, 0.6), hit(o + 15, 0.8)] : [])]) },
        { bars: 2, notes: [hit(12, 0.8), hit(28, 0.8), hit(31, 0.5)] },
        { bars: 8, notes: roll },
      ];
    },

    hat(r) {
      const accents = r.pick([[0.45, 0.3, 0.85, 0.35], [0.6, 0.3, 0.75, 0.45], [0.35, 0.55, 0.85, 0.3]]);
      const skip = r.pick([[], [3], [7, 15]]);
      return [
        { bars: 1, notes: Array.from({ length: 16 }, (_, s) => s).filter((s) => !skip.includes(s)).map((s) => hit(s, accents[s % 4])) },
        { bars: 2, notes: Array.from({ length: 32 }, (_, s) => hit(s, s % 32 >= 28 ? 0.6 + (s % 4) * 0.13 : accents[(s * 3) % 4])) },
        { bars: 1, notes: [0, 2, 4, 6, 8, 10, 12, 14].map((s) => hit(s, s % 4 ? 0.8 : 0.45)) },
        { bars: 1, notes: [2, 6, 10, 14].map((s) => hit(s, 0.7)) },
      ];
    },

    ohat(r) {
      const off = [2, 6, 10, 14];
      return [
        { bars: 1, notes: off.map((s) => hit(s, 0.8)) },
        { bars: 2, notes: [...off, ...off.map((s) => s + 16), r.pick([23, 27, 31])].sort((a, b) => a - b).map((s) => hit(s, s % 4 === 2 ? 0.8 : 0.55)) },
        { bars: 1, notes: [hit(6, 0.7), hit(14, 0.8)] },
        { bars: 2, notes: [hit(14, 0.7), hit(30, 0.8)] },
      ];
    },

    perc(r) {
      // Hits spread as evenly as possible over an odd length (Euclid): the usual source of rolling percussion.
      const euclid = (hits, steps, turn) => Array.from({ length: steps }, (_, i) => i).filter((i) => ((i + turn) * hits) % steps < hits);
      const tones = [0, r.pick([2, 4]), r.pick([-3, 4]), 7];
      const line = (hits, bars, density) => {
        const base = euclid(hits, 16, r.int(0, 5));
        return { bars, notes: eachBar(bars, (b, o) => base.filter((s) => (b === bars - 1 && s > 10) || r.chance(density)).map((s, i) => note(o + s, tones[(i + (b % 2)) % 4], 1, r.pick([0.45, 0.6, 0.85])))) };
      };
      return [line(5, 2, 1), line(7, 2, 0.95), line(3, 4, 0.6), line(9, 2, 0.9)];
    },

    bass(r, style, prog) {
      const rootAt = (bar) => fold(prog[bar % 4], -3, 3);
      const turn = r.pick([1, 2, -1]); // the step away from the root at the end of a phrase
      const make = (bars, move) => ({
        bars,
        notes: eachBar(bars, (b, o) => {
          const base = rootAt(b);
          return Array.from({ length: 4 }, (_, beat) => {
            const last = move && b === bars - 1 && beat >= 2;
            const d = base + (last ? turn * (beat - 1) : 0);
            const at = o + beat * 4;
            if (style.bass === "rolling") return [note(at + 1, d, 1, 0.75), note(at + 2, d, 1, 0.85), note(at + 3, d, 1, move && beat === 3 ? 1 : 0.8)];
            if (style.bass === "goa") {
              const up = octave.includes(beat) ? 7 : 0;
              return [note(at + 1, d, 1, 0.7), note(at + 2, d + up, 1, up ? 1 : 0.85), note(at + 3, d, 1, 0.75)];
            }
            if (style.bass === "gallop") return [note(at + 2, d, 1, 0.9), note(at + 3, d, 1, 0.7), ...(move && beat === 1 ? [note(at + 1, d, 1, 0.55)] : [])];
            return [note(at + 2, d, 2, 0.9), ...(move && beat % 2 ? [note(at + 1, d + 7, 1, 0.6)] : [])]; // offbeat
          }).flat();
        }),
      });
      const octave = r.pick([[1, 3], [3], [0, 2], [1]]);
      const bars = prog.some((d) => d !== prog[0]) ? 4 : 2;
      return [
        make(bars, false),
        make(4, true),
        { bars: 4, notes: eachBar(4, (b, o) => [0, 1, 2, 3].map((beat) => note(o + beat * 4 + 2, rootAt(b) + (beat % 2 ? 7 : 0), 2, 0.85))) },
        { bars: 4, notes: eachBar(4, (b, o) => [note(o + 2, rootAt(b), 6, 0.8), note(o + 10, rootAt(b), 4, 0.7)]) },
      ];
    },

    acid(r, style, prog) {
      const pool = [0, 0, 0, 0, 0, 7, 7, 1, 2, 4, -1, -3];
      const cell = (density, high) => Array.from({ length: 16 }, (_, s) => {
        if (s && !r.chance(density)) return null;
        const d = s === 0 ? 0 : r.pick(pool) + (high && r.chance(0.35) ? 7 : 0);
        return { d, v: r.chance(0.28) ? 1 : 0.7, g: s > 0 && r.chance(0.26) ? 1 : 0 };
      });
      const vary = (bar, times) => {
        const out = bar.map((x) => x && { ...x });
        for (let i = 0; i < times; i++) {
          const s = r.int(2, 15);
          out[s] = r.chance(0.25) ? null : { d: r.pick(pool), v: r.chance(0.4) ? 1 : 0.7, g: r.chance(0.35) ? 1 : 0 };
        }
        return out;
      };
      const line = (bars) => ({
        bars: bars.length,
        notes: bars.flatMap((bar, b) => bar.flatMap((x, s) => {
          if (!x) return [];
          // A slide needs a note right before it to come from.
          return [note(b * 16 + s, fold(x.d + prog[b % 4], -7, 11), 1, x.v, x.g && bar[s - 1] ? 1 : 0)];
        })),
      });
      const a = cell(0.78, false), c = cell(0.92, true), d = cell(0.34, false);
      const a2 = vary(a, 2);
      return [line([a, a2, a, vary(a, 4)]), line([vary(a, 5), a2, vary(a, 5), vary(a, 6)]), line([c, vary(c, 3), c, vary(c, 5)]), line([d, d, d, vary(d, 3)])];
    },

    lead: (r, style, prog) => MELODIES[style.melody](r, prog),

    arp(r, style, prog) {
      const shapes = [[0, 2, 4, 7], [7, 4, 2, 0, 2, 4], [0, 4, 7, 9, 7, 4], [0, 7, 4], [0, 2, 4, 7, 9], [4, 0, 7, 2, 4, 9, 7, 2]];
      const make = (shape, every, len, lift = 0) => ({
        bars: 4,
        notes: eachBar(4, (b, o) => {
          const base = fold(prog[b], -3, 3), out = [];
          for (let s = 0; s < 16; s += every) {
            const i = (o + s) / every;
            out.push(note(o + s, base + shape[i % shape.length] + lift, len, s % 4 === 0 ? 0.85 : s % 4 === 2 ? 0.7 : 0.5));
          }
          return out;
        }),
      });
      const a = r.pick(shapes);
      let b = r.pick(shapes);
      if (b === a) b = shapes[(shapes.indexOf(a) + 1) % shapes.length];
      return [make(a, 1, 1), make(b, 1, 1), make(r.pick([[0, 4, 7], [0, 2, 7, 4, 9]]), 1, 1, 2), make(a, 2, 2)];
    },

    pad(r, style, prog) {
      const chord = (deg) => {
        const tones = [0, 2, 4].map((t) => fold(deg + t, -2, 4));
        return [...new Set(tones)];
      };
      const held = (roots, extra = []) => {
        const notes = [];
        for (let b = 0; b < roots.length; b++) {
          if (b && roots[b] === roots[b - 1]) continue; // the chord before is still held
          let len = 1;
          while (b + len < roots.length && roots[b + len] === roots[b]) len++;
          for (const d of [...chord(roots[b]), ...extra.map((x) => fold(roots[b] + x, -7, 9))]) notes.push(note(b * 16, d, len * 16, 0.75));
        }
        return { bars: roots.length, notes };
      };
      const other = prog.every((d) => d === prog[0]) ? r.pick([[0, 0, 5, 6], [0, 0, 1, 1], [0, 5, 0, 6]]) : [prog[0], prog[1], prog[2], prog[2]];
      const stab = r.pick([[0, 3, 6, 10], [0, 3, 6, 8, 11, 14], [2, 6, 10, 14]]);
      return [
        held(prog, [7]),
        held(other, [7]),
        { bars: 4, notes: [-7, 0, 4].map((d) => note(0, d, 64, 0.7)) },
        { bars: 4, notes: eachBar(4, (b, o) => stab.flatMap((s) => chord(prog[b]).map((d) => note(o + s, d, 2, 0.8)))) },
      ];
    },

    fx(r) {
      const fx = (s, kind, l, v = 0.8) => ({ s, d: E.FX_KINDS.indexOf(kind), l, v, g: 0 });
      return [
        { bars: 8, notes: [fx(64, "Riser", 64, 0.8), fx(112, "Reverse", 16, 0.7)] },
        { bars: 8, notes: [fx(0, "Impact", 8, 0.9), fx(0, "Downlifter", 32, 0.6), fx(112, "Reverse", 16, 0.6)] },
        { bars: 8, notes: [fx(r.pick([28, 30, 24]), "Zap", 1, 0.7), fx(r.pick([48, 52]), "Alien", 12, 0.6), fx(r.pick([92, 94, 90]), "Zap", 1, 0.8), fx(112, "Alien", r.pick([8, 14]), 0.7)] },
        { bars: 8, notes: [fx(0, "Downlifter", 16, 0.5), fx(0, "Riser", 124, 1), fx(108, "Reverse", 16, 0.8)] },
      ];
    },
  };

  /** Vocals, chopped: a recording starts over and over in a syncopated rhythm, then plays in full. */
  GENERATORS.vocal = (r, style, prog, song) => Array.from({ length: PATTERNS }, () => {
    if (!song.vocals.length) return { bars: 4, notes: [] };
    const d = r.int(0, song.vocals.length - 1), full = vocalSteps(song, d);
    const starts = r.pick([[0, 3, 6, 8, 11, 14], [0, 2, 4, 6, 8, 11, 14], [0, 3, 6, 12, 14], [0, 1, 2, 4, 8, 9, 10, 12]]);
    const chops = starts.map((s, i) => ({ s, d, l: Math.min(r.pick([1, 2, 2]), (starts[i + 1] ?? 16) - s), v: i % 3 ? 0.65 : 0.85, g: 0 }));
    return { bars: full > 16 ? 4 : 2, notes: [...chops, { s: 16, d, l: full, v: 0.85, g: 0 }] };
  });

  const MELODIES = {
    /** Goa: notes in groups of 3+3+2, each led by a melody note that keeps returning to the root in between. */
    goa(r, prog) {
      const groups = r.pick([[3, 3, 2, 3, 3, 2], [3, 3, 3, 3, 2, 2], [4, 2, 2, 3, 3, 2], [2, 2, 3, 3, 3, 3]]);
      const walk = (from) => {
        let d = from;
        return groups.map(() => {
          const now = d;
          d = clamp(d + r.pick([-2, -1, -1, 1, 1, 2, 3]), 1, 9);
          return now;
        });
      };
      const fills = groups.map((len) => Array.from({ length: len - 1 }, () => { const x = r.next(); return x < 0.58 ? "root" : x < 0.82 ? "same" : ""; }));
      const bar = (peaks, b, shift) => {
        let s = b * 16;
        return groups.flatMap((len, i) => {
          const d = peaks[i] + shift, base = fold(prog[b], -2, 4), out = [note(s, d, 1, i % 3 === 0 ? 1 : 0.8)];
          fills[i].forEach((f, k) => { if (f) out.push(note(s + 1 + k, f === "root" ? base : d, 1, 0.55)); });
          s += len;
          return out;
        });
      };
      const run = (b, top) => Array.from({ length: 16 }, (_, i) => note(b * 16 + i, i % 2 ? 0 : top - i / 2, 1, i % 4 ? 0.65 : 0.95));
      const a = walk(r.pick([2, 4, 4])), b = walk(r.pick([4, 5, 7]));
      const alt = [...a.slice(0, 4), a[4] + r.pick([1, -1]), a[5] + r.pick([1, 2])];
      return [
        { bars: 4, notes: [...bar(a, 0, 0), ...bar(alt, 1, 0), ...bar(a, 2, 0), ...bar(alt, 3, r.pick([1, 2]))] },
        { bars: 4, notes: [...bar(b, 0, 0), ...bar(a, 1, 0), ...bar(b, 2, 0), ...run(3, 7)] },
        { bars: 4, notes: [...bar(a, 0, 5), ...bar(alt, 1, 5), ...bar(b, 2, 3), ...run(3, 11)] },
        { bars: 4, notes: [note(0, a[0], 12, 0.7), note(24, a[1], 8, 0.6), note(32, a[2], 12, 0.7), note(56, a[3], 8, 0.6)] },
      ];
    },

    /** Uplifting: a dotted theme on chord notes, the same contour over each chord, with a lift at the end. */
    anthem(r, prog) {
      const rhythm = r.pick([[0, 3, 6, 8, 11, 14], [0, 3, 6, 10, 12], [0, 4, 6, 8, 12, 14], [0, 6, 8, 11, 14]]);
      const tones = [0, 2, 4, 7, 9, 11];
      let i = r.int(2, 3);
      const contour = rhythm.map(() => { const now = i; i = clamp(i + r.pick([-1, -1, 1, 1, 2, 0]), 1, 5); return now; });
      const bar = (b, lift, end) => rhythm.map((s, k) => {
        const len = (rhythm[k + 1] ?? 16) - s;
        let d = fold(prog[b], -3, 3) + tones[clamp(contour[k] + (end && k > rhythm.length - 3 ? 1 : 0), 0, 5)] + lift;
        if (k % 3 === 1 && len <= 3) d -= 1; // passing note
        return note(b * 16 + s, d, len, k === 0 ? 1 : 0.8);
      });
      const theme = (lift) => ({ bars: 4, notes: [0, 1, 2, 3].flatMap((b) => bar(b, lift, b % 2 === 1)) });
      const main = theme(0);
      const octaves = main.notes.flatMap((n) => (n.d + 7 <= DEGREES.notes[1] ? [n, { ...n, d: n.d + 7, v: n.v * 0.75 }] : [n]));
      return [
        main,
        { bars: 4, notes: [0, 1, 2, 3].flatMap((b) => bar(b, b === 3 ? 2 : 0, true)) },
        { bars: 4, notes: octaves },
        { bars: 4, notes: [0, 1, 2, 3].flatMap((b) => [note(b * 16, fold(prog[b], -3, 3) + tones[contour[0]], 12, 0.7), note(b * 16 + 12, fold(prog[b], -3, 3) + tones[contour[1]], 4, 0.6)]) },
      ];
    },

    /** Progressive, acid: a few notes with room for the delay. */
    sparse(r, prog) {
      const phrase = () => {
        const starts = r.pick([[0, 6, 12, 22], [2, 5, 14, 24], [0, 3, 10, 19, 26], [6, 12, 15, 28]]);
        let d = r.pick([2, 4, 7]);
        return starts.map((s) => {
          const n = [s, d, r.pick([1, 2, 3])];
          d = clamp(d + r.pick([-2, -1, 1, 2, 3]), 0, 9);
          return n;
        });
      };
      const at = (p, bar, shift = 0) => p.map(([s, d, l]) => note(bar * 16 + s, d + fold(prog[bar], -3, 3) + shift, l, s % 4 ? 0.7 : 0.9));
      const a = phrase(), b = phrase();
      return [
        { bars: 4, notes: [...at(a, 0), ...at(a.map((n, i) => (i === a.length - 1 ? [n[0], n[1] + 1, 4] : n)), 2)] },
        { bars: 4, notes: [...at(a, 0), ...at(b, 2)] },
        { bars: 4, notes: [...at(b, 0, 2), ...at(a, 2, 4)] },
        { bars: 4, notes: at(a.slice(0, 2).map(([s, d]) => [s, d, 8]), 0) },
      ];
    },
  };

  /** New versions of all four patterns of a channel, fitting the song's style, scale and chords. */
  function generatePatterns(song, id, seed) {
    const style = STYLES[song.style] ?? STYLES.goa;
    const patterns = GENERATORS[id](random(seed), style, song.prog, song);
    return patterns.map((p) => ({ bars: p.bars, notes: tidy(p.notes, p.bars * 16, E.CHANNELS.find((c) => c.id === id)) }));
  }

  /** Sorted notes inside the pattern, no two of the same pitch on one step; one note at a time on mono channels. */
  function tidy(notes, steps, def) {
    const seen = new Set();
    return notes
      .filter((n) => n.s >= 0 && n.s < steps)
      .sort((a, b) => a.s - b.s || a.d - b.d)
      .filter((n) => {
        const key = def.type === "mono" || def.kind === "hits" || def.kind === "vocal" ? n.s : `${n.s}/${n.d}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .map((n) => ({ ...n, l: clamp(n.l, 1, steps - n.s) }));
  }

  // ───────────── vocals ─────────────

  // Where a recording can go with one click. Each place has a pattern of the vocal channel to itself; D stays free.
  const PLACES = {
    quiet: { p: 0, name: "Quiet parts", hint: "Sections without kick and bass" },
    build: { p: 1, name: "Into the drop", hint: "Ends just before the bass comes in" },
    drop: { p: 2, name: "On the drop", hint: "Starts together with the bass" },
  };

  /** Length of a recording in steps. */
  const vocalSteps = (song, i) => Math.max(1, Math.ceil((song.vocals[i].seconds * song.bpm) / 15 - 0.05));

  /** What each section is to the vocals: "quiet", "build", "drop" or "". */
  function sectionRoles(song) {
    const has = (s, id) => Boolean(s?.cells[id]) && song.channels[id].patterns[s.cells[id].p].notes.length > 0;
    return song.sections.map((s, i, all) => {
      if (has(s, "bass")) return has(all[i - 1], "bass") ? "" : "drop";
      if (has(all[i + 1], "bass")) return "build";
      return has(s, "kick") ? "" : "quiet";
    });
  }

  /** The recordings (rows) that are in each place now. */
  function vocalPlaces(song) {
    return Object.fromEntries(Object.entries(PLACES).map(([place, { p }]) => {
      const used = song.sections.some((s) => s.cells.vocal?.p === p);
      return [place, used ? [...new Set(song.channels.vocal.patterns[p].notes.map((n) => n.d))] : []];
    }));
  }

  /** The sections of a place. One bar is too short for a voice: such a section only counts if there is no other. */
  function placeSections(song, place) {
    const roles = sectionRoles(song), all = song.sections.filter((_, i) => roles[i] === place);
    const long = all.filter((s) => s.bars > 1);
    return long.length ? long : all;
  }

  /** The pattern that plays these recordings, one after the other, in a place. */
  function placedPattern(song, place, rows) {
    const shortest = Math.min(8, ...placeSections(song, place).map((s) => s.bars));
    const bars = Math.max(...BARS.filter((b) => b <= shortest)), total = bars * 16;
    const gap = place === "quiet" ? 16 : 4; // each one starts on a bar in quiet parts, on a beat elsewhere
    const notes = [];
    let at = 0;
    for (const d of rows) {
      if (at >= total) break;
      const l = vocalSteps(song, d);
      notes.push({ s: at, d, l, v: 0.8, g: 0 });
      at = Math.ceil((at + l) / gap) * gap;
    }
    if (place === "build") { // all of them later, so that the last one ends with the section
      const end = notes[notes.length - 1].s + notes[notes.length - 1].l;
      const later = Math.max(0, Math.floor((total - end) / 4) * 4);
      for (const n of notes) n.s += later;
    }
    return { bars, notes: tidy(notes, total, E.CHANNELS.find((c) => c.id === "vocal")) };
  }

  /** Puts these recordings into a place; an empty list clears it. Returns the sections of that place. */
  function placeVocals(song, place, rows) {
    const { p } = PLACES[place], sections = placeSections(song, place), used = rows.length > 0 && sections.length > 0;
    song.channels.vocal.patterns[p] = used ? placedPattern(song, place, rows) : { bars: 4, notes: [] };
    for (const s of song.sections) if (s.cells.vocal?.p === p && !(used && sections.includes(s))) delete s.cells.vocal;
    // A cell with the free pattern is someone's own idea: leave it.
    if (used) for (const s of sections) if (s.cells.vocal?.p !== 3) s.cells.vocal = { p, f: s.cells.vocal?.f ?? 0 };
    return sections;
  }

  /**
   * Runs change(), which alters how many steps recordings last (speed, tempo), and fits the notes to it: places are
   * filled again as long as nobody has edited their pattern; elsewhere, notes that played a whole recording do so again.
   */
  function keepingPlaces(song, change) {
    const { patterns } = song.channels.vocal, before = song.vocals.map((_, i) => vocalSteps(song, i));
    const places = Object.entries(vocalPlaces(song)).filter(([place, rows]) => rows.length && placeSections(song, place).length
      && JSON.stringify(placedPattern(song, place, rows)) === JSON.stringify(patterns[PLACES[place].p]));
    change();
    const filled = new Set(places.map(([place, rows]) => {
      const { p } = PLACES[place];
      patterns[p] = placedPattern(song, place, rows);
      return p;
    }));
    patterns.forEach((pattern, p) => {
      if (filled.has(p)) return;
      for (const n of pattern.notes) if (n.l === before[n.d]) n.l = clamp(vocalSteps(song, n.d), 1, pattern.bars * 16 - n.s);
    });
  }

  function removeVocal(song, row) {
    song.vocals.splice(row, 1);
    for (const pattern of song.channels.vocal.patterns) {
      pattern.notes = pattern.notes.filter((n) => n.d !== row).map((n) => (n.d > row ? { ...n, d: n.d - 1 } : n));
    }
    song.channels.vocal.patterns.forEach((pattern, p) => {
      if (!pattern.notes.length) for (const s of song.sections) if (s.cells.vocal?.p === p) delete s.cells.vocal;
    });
  }

  /** Takes the recordings, their sound and their places over into another song. */
  function carryVocals(from, to) {
    if (!from.vocals.length) return;
    const { patterns, ...sound } = structuredClone(from.channels.vocal);
    to.vocals = structuredClone(from.vocals);
    Object.assign(to.channels.vocal, sound);
    to.channels.vocal.patterns[3] = patterns[3];
    for (const [place, rows] of Object.entries(vocalPlaces(from))) if (rows.length) placeVocals(to, place, rows);
  }

  // ───────────── songs ─────────────

  const defaults = (list) => Object.fromEntries(list.map(([key, , , , value]) => [key, value]));

  function emptyChannel(def, preset) {
    const presets = PRESETS[def.id];
    return {
      ...defaults(E.PARAMS.strip), ...STRIPS[def.id], mute: false, solo: false,
      params: { ...defaults(E.PARAMS[def.type]), ...(presets[preset] ?? Object.values(presets)[0]) },
      patterns: Array.from({ length: PATTERNS }, () => ({ bars: def.kind === "fx" ? 8 : def.kind === "vocal" ? 4 : 2, notes: [] })),
    };
  }

  const parseSections = (list) => list.split(", ").map((text, i) => {
    const at = text.lastIndexOf(" ");
    return { id: i + 1, name: text.slice(0, at), bars: Number(text.slice(at + 1)), cells: {} };
  });

  /** A complete track in one of the STYLES; the same seed gives the same track. short: exactly 30 seconds. */
  function createSong(styleId, seed = Math.floor(Math.random() * 2 ** 32), { short = false } = {}) {
    const style = STYLES[styleId], r = random(seed);
    const song = {
      version: 1, name: `${style.name} ${String(seed % 10000).padStart(4, "0")}`, style: styleId, seed,
      prog: r.pick(style.progs), bpm: r.int(...style.bpm), swing: style.swing, key: r.pick(style.keys), scale: r.pick(style.scales),
      mix: { ...defaults(E.PARAMS.mix), ...style.mix }, channels: {}, sections: [], exact: short, vocals: [],
    };
    for (const def of E.CHANNELS) {
      song.channels[def.id] = emptyChannel(def, style.sounds[def.id]);
      if (def.kind === "vocal") continue; // nothing to sing yet
      song.channels[def.id].volume = style.levels?.[def.id] ?? song.channels[def.id].volume;
      song.channels[def.id].patterns = generatePatterns(song, def.id, r.int(0, 2 ** 31));
    }
    const tempo = style.bpm[1] >= 144 ? SHORT.fast : SHORT.slow;
    song.sections = parseSections(short ? tempo.sections : style.sections);
    if (short) {
      song.bpm = tempo.bpm;
      song.name += " (30 s)";
      shortPatterns(song);
    }
    for (const [id, row] of Object.entries(short ? { ...SHORT.plan, ...style.short } : style.plan)) {
      row.trim().split(/\s+/).forEach((token, i) => {
        if (token !== ".") song.sections[i].cells[id] = { p: "ABCD".indexOf(token[0]), f: token[1] === ">" ? 1 : token[1] === "<" ? -1 : 0 };
      });
    }
    return song;
  }

  /** Sounds and an empty arrangement, to start from nothing. */
  function emptySong() {
    const song = createSong("goa", 1);
    song.name = "Untitled";
    for (const def of E.CHANNELS) song.channels[def.id].patterns = emptyChannel(def).patterns;
    song.channels.kick.patterns = generatePatterns(song, "kick", 1);
    song.sections = ["Intro", "Main", "Break", "Main 2", "Outro"].map((name, i) => ({ id: i + 1, name, bars: 8, cells: name === "Break" ? {} : { kick: { p: 0, f: 0 } } }));
    return song;
  }

  /** Makes a song from a file or an older version safe to use: every value present, of the right type and in range. */
  function normalizeSong(raw) {
    if (typeof raw !== "object" || raw === null || typeof raw.channels !== "object" || raw.channels === null || !Array.isArray(raw.sections)) {
      throw new Error("This is not a Trance studio track.");
    }
    if (raw.version > 1) throw new Error("This track was made with a newer version of the Trance studio.");
    const num = (v, lo, hi, fallback) => (typeof v === "number" && Number.isFinite(v) ? clamp(v, lo, hi) : fallback);
    const int = (v, lo, hi, fallback) => Math.round(num(v, lo, hi, fallback));
    const text = (v, fallback) => (typeof v === "string" && v.trim() ? v.trim().slice(0, 100) : fallback);
    const values = (list, from) => Object.fromEntries(list.map(([key, , lo, hi, value, format]) => {
      const x = num(from?.[key], lo, hi, value);
      return [key, format === "steps" || format === "oct" ? Math.round(x) : x];
    }));
    const song = {
      version: 1, name: text(raw.name, "Untitled"), style: STYLES[raw.style] ? raw.style : "goa", seed: int(raw.seed, 0, 2 ** 32, 0),
      prog: Array.from({ length: 4 }, (_, i) => int(raw.prog?.[i], 0, 6, 0)),
      bpm: num(raw.bpm, 60, 200, 142), swing: num(raw.swing, 0, 0.6, 0), key: int(raw.key, 0, 11, 4),
      scale: E.SCALES[raw.scale] ? raw.scale : "phrygian", mix: values(E.PARAMS.mix, raw.mix), channels: {}, sections: [],
      exact: raw.exact === true, vocals: [],
    };
    const key = (v) => (typeof v === "string" && /^[\w-]{1,40}$/.test(v) ? v : null);
    song.vocals = (Array.isArray(raw.vocals) ? raw.vocals : []).filter((v) => key(v?.take)).slice(0, MAX_VOCALS).map((v, i) => ({
      name: text(v.name, `Vocal ${i + 1}`), take: v.take, voice: Object.hasOwn(V.VOICES, v.voice) ? v.voice : "original",
      pitch: num(v.pitch, -12, 12, 0), size: num(v.size, 0.7, 1.4, 1), speed: num(v.speed, 0.5, 1.6, 1), seconds: num(v.seconds, 0.1, 30, 1),
    }));
    for (const def of E.CHANNELS) {
      const c = raw.channels[def.id];
      const base = emptyChannel(def);
      const [lo, hi] = DEGREES[def.kind];
      song.channels[def.id] = {
        ...values(E.PARAMS.strip.map((p) => [...p.slice(0, 4), base[p[0]], p[5]]), c),
        mute: c?.mute === true, solo: c?.solo === true, params: values(E.PARAMS[def.type], c?.params),
        patterns: base.patterns.map((empty, i) => {
          const p = c?.patterns?.[i];
          if (!p || !Array.isArray(p.notes)) return empty;
          const bars = BARS.includes(p.bars) ? p.bars : 4;
          const notes = p.notes.filter((n) => typeof n === "object" && n !== null && Number.isFinite(n.s) && (def.kind !== "vocal" || n.d < song.vocals.length)).slice(0, 2000)
            .map((n) => ({ s: Math.floor(n.s), d: int(n.d, lo, hi, 0), l: int(n.l, 1, bars * 16, 1), v: num(n.v, 0.05, 1, 0.8), g: n.g ? 1 : 0 }));
          return { bars, notes: tidy(notes, bars * 16, def) };
        }),
      };
    }
    song.sections = raw.sections.filter((s) => typeof s === "object" && s !== null).slice(0, 64).map((s, i) => ({
      id: i + 1, name: text(s.name, `Part ${i + 1}`), bars: SECTION_BARS.includes(s.bars) ? s.bars : 8,
      cells: Object.fromEntries(E.CHANNELS.flatMap(({ id }) => {
        const cell = s.cells?.[id];
        return cell && Number.isInteger(cell.p) && cell.p >= 0 && cell.p < PATTERNS ? [[id, { p: cell.p, f: Math.sign(num(cell.f, -1, 1, 0)) }]] : [];
      })),
    }));
    if (!song.sections.length) song.sections.push({ id: 1, name: "Part 1", bars: 8, cells: {} });
    return song;
  }

  const api = {
    PRESETS, STYLES, SHORT, PLACES, BARS, SECTION_BARS, DEGREES, PATTERNS, MAX_VOCALS,
    createSong, emptySong, normalizeSong, generatePatterns, tidy,
    vocalSteps, sectionRoles, vocalPlaces, placeVocals, keepingPlaces, removeVocal, carryVocals,
  };
  root.TranceSongs = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
