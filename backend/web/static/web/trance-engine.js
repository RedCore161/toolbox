"use strict";
// Trance studio, sound engine: synthesizers, drums, vocals, effects and the sequencer, computed sample by sample in plain JS.
// The same file runs as an AudioWorklet (live), inside the export worker (trance-render.js), on the page itself when
// AudioWorklet is missing (plain HTTP from another device), and in Node (web/tests). No DOM, no Web Audio nodes.

(function (root) {
  const TAU = 2 * Math.PI;
  const BLOCK = 128; // longest stretch rendered at once
  const CONTROL = 8; // filter coefficients follow their envelopes every 8 samples
  const STEPS_PER_BAR = 16;

  // ───────────── channels and their parameters (the page builds its controls from these) ─────────────

  // kind: "hits" = on/off steps, "notes" = piano roll in scale degrees, "fx" = piano roll with one row per effect,
  // "vocal" = one row per recording.
  // octave: where degree 0 sits, in octaves above the bass root (about 39-73 Hz).
  const CHANNELS = [
    { id: "kick", name: "Kick", type: "kick", kind: "hits" },
    { id: "clap", name: "Clap / snare", type: "clap", kind: "hits" },
    { id: "hat", name: "Closed hat", type: "hat", kind: "hits" },
    { id: "ohat", name: "Open hat", type: "hat", kind: "hits" },
    { id: "perc", name: "Percussion", type: "perc", kind: "notes", octave: 2 },
    { id: "bass", name: "Bass", type: "mono", kind: "notes", octave: 0 },
    { id: "acid", name: "Acid 303", type: "mono", kind: "notes", octave: 1 },
    { id: "lead", name: "Lead", type: "poly", kind: "notes", octave: 3 },
    { id: "arp", name: "Arp", type: "poly", kind: "notes", octave: 3 },
    { id: "pad", name: "Pad", type: "poly", kind: "notes", octave: 2 },
    { id: "fx", name: "Effects", type: "fx", kind: "fx", octave: 2 },
    { id: "vocal", name: "Vocals", type: "vocal", kind: "vocal" }, // last: the others make room for it
  ];
  const FX_KINDS = ["Riser", "Downlifter", "Impact", "Zap", "Reverse", "Alien"];

  // [key, label, min, max, default, format, curve]; curve "exp" = the slider moves in octaves.
  // format "steps" is a choice of note lengths.
  const PARAMS = {
    kick: [
      ["tune", "Tune", -7, 7, 0, "semi"],
      ["punch", "Punch", 0, 1, 0.6, "pct"],
      ["decay", "Length", 0.08, 0.6, 0.24, "time", "exp"],
      ["click", "Click", 0, 1, 0.35, "pct"],
      ["drive", "Drive", 0, 1, 0.3, "pct"],
    ],
    clap: [
      ["tone", "Tone", 500, 5000, 1500, "hz", "exp"],
      ["decay", "Length", 0.04, 0.6, 0.16, "time", "exp"],
      ["body", "Snare body", 0, 1, 0.15, "pct"],
      ["width", "Width", 0, 1, 0.6, "pct"],
    ],
    hat: [
      ["tone", "Tone", 2500, 13000, 8000, "hz", "exp"],
      ["decay", "Length", 0.012, 0.6, 0.04, "time", "exp"],
      ["metal", "Metal", 0, 1, 0.4, "pct"],
    ],
    perc: [
      ["sweep", "Pitch drop", 0, 1, 0.4, "pct"],
      ["decay", "Length", 0.03, 0.8, 0.14, "time", "exp"],
      ["fm", "Metal (FM)", 0, 1, 0.2, "pct"],
      ["noise", "Noise", 0, 1, 0.1, "pct"],
    ],
    mono: [
      ["wave", "Saw ↔ square", 0, 1, 0, "pct"],
      ["sub", "Sub", 0, 1, 0, "pct"],
      ["cutoff", "Cutoff", 40, 8000, 400, "hz", "exp"],
      ["res", "Resonance", 0, 1, 0.5, "pct"],
      ["env", "Envelope", 0, 1, 0.5, "pct"],
      ["decay", "Decay", 0.03, 1.5, 0.2, "time", "exp"],
      ["accent", "Accent", 0, 1, 0.6, "pct"],
      ["gate", "Note length", 0.2, 1, 0.7, "pct"],
      ["glide", "Slide time", 0.01, 0.25, 0.05, "time", "exp"],
      ["drive", "Drive", 0, 1, 0.3, "pct"],
    ],
    poly: [
      ["octave", "Octave", -2, 2, 0, "oct"],
      ["wave", "Saw ↔ square", 0, 1, 0, "pct"],
      ["detune", "Detune", 0, 1, 0.35, "pct"],
      ["cutoff", "Cutoff", 100, 16000, 3000, "hz", "exp"],
      ["res", "Resonance", 0, 1, 0.3, "pct"],
      ["env", "Envelope", 0, 1, 0.4, "pct"],
      ["attack", "Attack", 0.001, 2, 0.003, "time", "exp"],
      ["decay", "Decay", 0.03, 3, 0.25, "time", "exp"],
      ["sustain", "Sustain", 0, 1, 0.5, "pct"],
      ["release", "Release", 0.01, 4, 0.12, "time", "exp"],
      ["lfo", "Filter LFO", 0, 1, 0, "pct"],
      ["lfoRate", "LFO cycle", 1, 128, 16, "steps"],
      ["gate", "Trance gate", 0, 1, 0, "pct"],
      ["drive", "Drive", 0, 1, 0.1, "pct"],
    ],
    fx: [
      ["tone", "Tone", 0.25, 4, 1, "x", "exp"],
      ["res", "Resonance", 0, 1, 0.5, "pct"],
      ["mix", "Noise ↔ tone", 0, 1, 0.35, "pct"],
      ["wobble", "Wobble", 0, 1, 0.3, "pct"],
    ],
    vocal: [
      ["echo", "Echo", 0, 1, 0.35, "pct"],
      ["echoTime", "Echo time", 1, 8, 3, "steps"],
      ["repeats", "Echo repeats", 0, 0.92, 0.5, "pct"],
      ["low", "Low cut", 40, 1500, 130, "hz", "exp"],
      ["high", "High cut", 800, 15000, 15000, "hz", "exp"],
      ["drive", "Drive", 0, 1, 0, "pct"],
      ["gate", "Trance gate", 0, 1, 0, "pct"],
      ["room", "Make room", 0, 1, 0.5, "pct"],
    ],
    // Every channel's strip in the mixer.
    strip: [
      ["volume", "Volume", 0, 1.5, 0.8, "pct"],
      ["pan", "Pan", -1, 1, 0, "pan"],
      ["delay", "Delay", 0, 1, 0, "pct"],
      ["reverb", "Reverb", 0, 1, 0, "pct"],
      ["duck", "Sidechain", 0, 1, 0, "pct"],
    ],
    // The song's shared effects and the master.
    mix: [
      ["delaySteps", "Delay time", 1, 8, 3, "steps"],
      ["feedback", "Delay feedback", 0, 0.9, 0.45, "pct"],
      ["reverbTime", "Reverb length", 0.4, 10, 2.8, "time", "exp"],
      ["drive", "Master drive", 0, 1, 0.25, "pct"],
      ["volume", "Master volume", 0, 1.5, 1, "pct"],
    ],
  };

  const SCALES = {
    phrygian: { name: "Phrygian", steps: [0, 1, 3, 5, 7, 8, 10] },
    dominant: { name: "Phrygian dominant", steps: [0, 1, 4, 5, 7, 8, 10] },
    minor: { name: "Natural minor", steps: [0, 2, 3, 5, 7, 8, 10] },
    harmonic: { name: "Harmonic minor", steps: [0, 2, 3, 5, 7, 8, 11] },
    hungarian: { name: "Hungarian minor", steps: [0, 2, 3, 6, 7, 8, 11] },
    dorian: { name: "Dorian", steps: [0, 2, 3, 5, 7, 9, 10] },
  };
  const NOTE_NAMES = ["C", "C♯", "D", "D♯", "E", "F", "F♯", "G", "G♯", "A", "A♯", "B"];

  /** MIDI note of the bass root for a key (0 = C): always between D♯1 and D2, where a club system has its weight. */
  const rootMidi = (key) => 27 + ((((key - 3) % 12) + 12) % 12);
  /** MIDI note of a scale degree; 7 degrees are an octave, negative degrees go down. */
  function degreeMidi(song, degree, octave = 0) {
    const steps = (SCALES[song.scale] ?? SCALES.phrygian).steps;
    const oct = Math.floor(degree / 7);
    return rootMidi(song.key) + 12 * (oct + octave) + steps[degree - 7 * oct];
  }
  const midiHz = (m) => 440 * Math.pow(2, (m - 69) / 12);

  // ───────────── building blocks ─────────────

  /** tanh, close enough for saturation and about five times faster. */
  function sat(x) {
    if (x > 3) return 1;
    if (x < -3) return -1;
    const x2 = x * x;
    return (x * (27 + x2)) / (27 + 9 * x2);
  }

  // Band-limited step: rounds the edge of a saw or square over two samples, against aliasing.
  function blep(p, dt) {
    if (p < dt) { p /= dt; return p + p - p * p - 1; }
    if (p > 1 - dt) { p = (p - 1) / dt; return p * p + p + p + 1; }
    return 0;
  }

  let noiseState = 0x12345678;
  /** White noise, -1..1 (xorshift: reproducible, unlike Math.random). */
  function noise() {
    noiseState ^= noiseState << 13;
    noiseState ^= noiseState >>> 17;
    noiseState ^= noiseState << 5;
    return noiseState / 2147483648;
  }

  /** Per-sample factor of an exponential that falls to 37 % in `seconds`. */
  const fall = (seconds, sr) => Math.exp(-1 / (Math.max(1e-4, seconds) * sr));

  /** Two-pole state variable filter (topology-preserving, stable while its cutoff moves). */
  class Svf {
    constructor() { this.s1 = 0; this.s2 = 0; this.k = 1; this.a1 = 0; this.a2 = 0; this.a3 = 0; }
    set(hz, res, sr) {
      const g = Math.tan(Math.PI * Math.min(0.45, Math.max(5, hz) / sr));
      this.k = 2 - 1.92 * res;
      this.a1 = 1 / (1 + g * (g + this.k));
      this.a2 = g * this.a1;
      this.a3 = g * this.a2;
    }
    reset() { this.s1 = 0; this.s2 = 0; }
    lp(x) {
      const v3 = x - this.s2;
      const v1 = this.a1 * this.s1 + this.a2 * v3;
      const v2 = this.s2 + this.a2 * this.s1 + this.a3 * v3;
      this.s1 = 2 * v1 - this.s1;
      this.s2 = 2 * v2 - this.s2;
      return v2;
    }
    bp(x) {
      const v3 = x - this.s2;
      const v1 = this.a1 * this.s1 + this.a2 * v3;
      const v2 = this.s2 + this.a2 * this.s1 + this.a3 * v3;
      this.s1 = 2 * v1 - this.s1;
      this.s2 = 2 * v2 - this.s2;
      return v1 * this.k;
    }
    hp(x) {
      const v3 = x - this.s2;
      const v1 = this.a1 * this.s1 + this.a2 * v3;
      const v2 = this.s2 + this.a2 * this.s1 + this.a3 * v3;
      this.s1 = 2 * v1 - this.s1;
      this.s2 = 2 * v2 - this.s2;
      return x - this.k * v1 - v2;
    }
  }

  // ───────────── instruments ─────────────
  // Each one has trigger(note) and render(L, R, n, ctx), which ADDS n samples and returns whether it still sounds.
  // note: { hz, len (samples), vel (0..1), slide, degree }. ctx: { sweep, step, lfoPos } from the sequencer.

  class Kick {
    constructor(sr) { this.sr = sr; this.on = false; }
    trigger(note, p, rootHz) {
      this.on = true;
      this.t = 0;
      this.e1 = 1; this.e2 = 1; this.e3 = 1; this.e4 = 1; // envelopes: pitch, first snap, level, click
      this.phase = 0;
      this.vel = 0.4 + 0.6 * note.vel;
      this.hz = rootHz * Math.pow(2, p.tune / 12);
    }
    render(L, R, n, p) {
      if (!this.on) return false;
      const { sr } = this;
      const body = fall(0.012 + 0.022 * p.punch, sr), snap = fall(0.0035, sr), amp = fall(p.decay * 0.5, sr), tick = fall(0.0025, sr);
      const pre = 1 + 7 * p.drive * p.drive + p.drive, post = 0.95 / sat(pre);
      const hold = 0.35 * p.decay * sr;
      for (let i = 0; i < n; i++, this.t++) {
        const hz = this.hz * (1 + (2 + 5 * p.punch) * this.e1 + (8 + 26 * p.punch) * this.e2);
        this.phase += hz / sr;
        this.e1 *= body;
        this.e2 *= snap;
        if (this.t > hold) this.e3 *= amp;
        this.e4 *= tick;
        let x = Math.sin(TAU * this.phase) * this.e3;
        x = sat(x * pre) * post + noise() * this.e4 * p.click * 0.5;
        if (this.t < 24) x *= this.t / 24;
        x *= this.vel * 0.8;
        L[i] += x;
        R[i] += x;
      }
      if (this.e3 < 1e-4) this.on = false;
      return this.on;
    }
  }

  class Clap {
    constructor(sr) { this.sr = sr; this.on = false; this.fl = new Svf(); this.fr = new Svf(); }
    trigger(note) { this.on = true; this.t = 0; this.vel = note.vel; this.tail = 1; this.burst = 1; this.eb = 1; this.phase = 0; }
    render(L, R, n, p) {
      if (!this.on) return false;
      const { sr } = this;
      this.fl.set(p.tone, 0.35, sr);
      this.fr.set(p.tone * (1 + 0.12 * p.width), 0.35, sr);
      const tail = fall(p.decay * 0.45, sr), burst = fall(0.0035, sr), eb = fall(0.05, sr);
      const gap = Math.round(0.0105 * sr);
      for (let i = 0; i < n; i++, this.t++) {
        // Three quick claps, then the tail.
        if (this.t === gap || this.t === 2 * gap) this.burst = 1;
        const env = this.t < 2 * gap ? this.burst : this.tail;
        this.burst *= burst;
        if (this.t >= 2 * gap) this.tail *= tail;
        const a = noise(), b = noise();
        this.phase += (185 + 160 * this.eb) / sr;
        this.eb *= eb;
        const body = Math.sin(TAU * this.phase) * this.eb * p.body * 0.9;
        const g = env * this.vel * 2.6;
        L[i] += this.fl.bp(a) * g + body * this.vel;
        R[i] += this.fr.bp(a * (1 - p.width) + b * p.width) * g + body * this.vel;
      }
      if (this.tail < 1e-4) this.on = false;
      return this.on;
    }
  }

  const METAL_HZ = [205.3, 304.4, 369.6, 522.7, 540, 800];
  class Hat {
    constructor(sr) { this.sr = sr; this.on = false; this.f1 = new Svf(); this.f2 = new Svf(); this.ph = new Float64Array(6); }
    trigger(note) { this.on = true; this.t = 0; this.vel = note.vel; this.env = 1; }
    render(L, R, n, p) {
      if (!this.on) return false;
      const { sr, ph } = this;
      this.f1.set(p.tone, 0.45, sr);
      this.f2.set(p.tone * 0.8, 0.2, sr);
      const env = fall(p.decay * 0.5, sr);
      for (let i = 0; i < n; i++, this.t++) {
        let m = 0;
        for (let k = 0; k < 6; k++) {
          ph[k] += (METAL_HZ[k] * 5.1) / sr;
          if (ph[k] >= 1) ph[k] -= 1;
          m += ph[k] < 0.5 ? 1 : -1;
        }
        const a = noise();
        let x = this.f2.hp(this.f1.hp(a * (1 - p.metal) + m * 0.3 * p.metal)) * this.env * this.vel * 1.7;
        if (this.t < 12) x *= this.t / 12;
        this.env *= env;
        L[i] += x;
        R[i] += x;
      }
      if (this.env < 1e-4) this.on = false;
      return this.on;
    }
  }

  class Perc {
    constructor(sr) { this.sr = sr; this.on = false; this.f = new Svf(); }
    trigger(note) {
      this.on = true; this.t = 0; this.vel = note.vel; this.hz = note.hz;
      this.phase = 0; this.mod = 0; this.env = 1; this.drop = 1;
    }
    render(L, R, n, p) {
      if (!this.on) return false;
      const { sr } = this;
      this.f.set(Math.min(9000, this.hz * 8), 0.3, sr);
      const env = fall(p.decay * 0.45, sr), drop = fall(0.018, sr);
      for (let i = 0; i < n; i++, this.t++) {
        const hz = this.hz * (1 + 4 * p.sweep * this.drop);
        this.phase += hz / sr;
        this.mod += (hz * 1.414) / sr;
        const fm = Math.sin(TAU * this.mod) * p.fm * 3 * this.env;
        let x = Math.sin(TAU * this.phase + fm) * (1 - 0.6 * p.noise) + this.f.bp(noise()) * p.noise * 2;
        x *= this.env * this.vel * 1.1;
        if (this.t < 16) x *= this.t / 16;
        this.env *= env;
        this.drop *= drop;
        L[i] += x;
        R[i] += x;
      }
      if (this.env < 1e-4) this.on = false;
      return this.on;
    }
  }

  /**
   * Bass and acid line: one oscillator into a four-pole ladder filter with saturation in its feedback loop, in the
   * manner of a TB-303. A slide keeps the envelopes running and glides to the new pitch; an accent opens the filter
   * further and shortens the decay.
   */
  class Mono {
    constructor(sr, tight) {
      this.sr = sr;
      this.tight = tight; // bass: every note starts at the same point of the wave, so all of them hit alike
      this.on = false;
      this.phase = 0;
      this.hz = 55; this.target = 55;
      this.amp = 0; this.env = 0; this.body = 1; this.gate = 0; this.level = 0; this.acc = 0;
      this.s1 = 0; this.s2 = 0; this.s3 = 0; this.s4 = 0; this.dc = 0;
      this.g = 0; this.k = 0; this.tick = 0;
    }
    trigger(note) {
      const legato = note.slide && this.on && this.gate > 0;
      this.target = note.hz;
      this.gate = note.len;
      if (!legato) {
        this.hz = note.hz;
        this.env = 1;
        this.body = 1;
        if (this.tight) this.phase = 0;
        this.acc = note.vel > 0.9 ? 1 : 0;
        this.level = 0.45 + 0.55 * note.vel;
      }
      this.on = true;
      this.tick = 0;
    }
    render(L, R, n, p, ctx) {
      if (!this.on) return false;
      const { sr } = this;
      const decay = fall(p.decay * (this.acc ? 1 - 0.45 * p.accent : 1), sr);
      const body = fall(1.2, sr);
      const attack = 1 - fall(0.0009, sr), release = 1 - fall(0.004, sr);
      const glide = 1 - fall(p.glide * 0.4, sr);
      const octaves = p.env * 5.5 * (1 + 0.35 * this.acc * p.accent);
      const res = Math.min(1, p.res * (1 + 0.15 * this.acc * p.accent));
      const loud = this.level * (1 + 0.35 * this.acc * p.accent);
      const pre = 1 + 14 * p.drive * p.drive, post = 0.5 / sat(0.5 * pre);
      for (let i = 0; i < n; i++) {
        if (this.tick-- <= 0) {
          this.tick = CONTROL;
          const hz = p.cutoff * ctx.sweep * Math.pow(2, octaves * this.env);
          const g = Math.tan(Math.PI * Math.min(0.42, Math.max(20, hz) / sr));
          this.g = g;
          // A little less feedback at the top keeps the peak from whistling.
          this.k = 4.15 * res * (1 - 0.18 * Math.min(1, hz / 9000));
        }
        this.hz += (this.target - this.hz) * glide;
        const dt = this.hz / sr;
        this.phase += dt;
        if (this.phase >= 1) this.phase -= 1;
        const ph = this.phase;
        const saw = 2 * ph - 1 - blep(ph, dt);
        let sq = ph < 0.5 ? 1 : -1;
        sq += blep(ph, dt) - blep(ph < 0.5 ? ph + 0.5 : ph - 0.5, dt);
        const x = (saw * (1 - p.wave) + sq * 0.75 * p.wave) * 0.8;

        // Zero-delay ladder: solve the loop for its output, saturate its input, then run the four poles.
        const { g, k } = this;
        const G = g / (1 + g), c = 1 / (1 + g);
        const S = c * (G * G * G * this.s1 + G * G * this.s2 + G * this.s3 + this.s4);
        const u = sat((x * (1 + 0.55 * k) - k * S) / (1 + k * G * G * G * G));
        let v = (u - this.s1) * G, y = v + this.s1; this.s1 = y + v;
        v = (y - this.s2) * G; y = v + this.s2; this.s2 = y + v;
        v = (y - this.s3) * G; y = v + this.s3; this.s3 = y + v;
        v = (y - this.s4) * G; y = v + this.s4; this.s4 = y + v;

        const open = this.gate > 0;
        this.amp += ((open ? this.body : 0) - this.amp) * (open ? attack : release);
        this.gate--;
        this.env *= decay;
        this.body *= body;
        y = sat(y * pre) * post + Math.sin(TAU * ph) * p.sub * 0.6;
        y *= this.amp * loud * 1.9;
        // One-pole high-pass at about 20 Hz: asymmetric waves would shift the zero line.
        this.dc += (y - this.dc) * 0.003;
        y -= this.dc;
        L[i] += y;
        R[i] += y;
      }
      if (this.gate <= 0 && this.amp < 1e-4) this.on = false;
      return this.on;
    }
  }

  const UNISON = [-1, -0.53, 0, 0.47, 0.96]; // detune of the five oscillators; uneven, so they never beat in step
  const UNISON_PAN = [0.85, -0.45, 0, 0.5, -0.9];
  class PolyVoice {
    constructor(sr) {
      this.sr = sr;
      this.on = false;
      this.age = 0;
      this.ph = new Float64Array(5);
      this.dt = new Float64Array(5);
      this.f = [new Svf(), new Svf(), new Svf(), new Svf()];
    }
    start(note, p) {
      this.fresh = !this.on;
      this.on = true;
      this.hz = note.hz * Math.pow(2, p.octave);
      this.gate = note.len;
      this.vel = 0.35 + 0.65 * note.vel;
      this.stage = 0;
      if (this.fresh) {
        this.amp = 0;
        for (let k = 0; k < 5; k++) this.ph[k] = Math.abs(noise());
        for (const f of this.f) f.reset();
      }
      this.env = 1;
      this.tick = 0;
    }
    render(L, R, n, p, ctx, steep) {
      const { sr, ph, dt, f } = this;
      const cents = 4 + 46 * p.detune * p.detune;
      for (let k = 0; k < 5; k++) dt[k] = (this.hz * Math.pow(2, (UNISON[k] * cents) / 1200)) / sr;
      const attack = 1 / (p.attack * sr), decay = 1 - fall(p.decay * 0.5, sr), release = fall(p.release * 0.4, sr);
      const envDecay = fall(p.decay * 0.7, sr);
      const spread = Math.min(1, 0.25 + p.detune);
      const pre = 1 + 5 * p.drive, post = 0.95 * (1 - 0.35 * p.drive);
      const w = p.wave;
      for (let i = 0; i < n; i++) {
        if (this.tick-- <= 0) {
          this.tick = CONTROL;
          const hz = Math.min(18000, p.cutoff * ctx.sweep * Math.pow(2, p.env * 5 * this.env + ctx.lfo * p.lfo * 2.5));
          f[0].set(hz, p.res * 0.95, sr); f[1].set(hz, p.res * 0.95, sr);
          if (steep) { f[2].set(hz * 1.1, 0.25, sr); f[3].set(hz * 1.1, 0.25, sr); }
        }
        let l = 0, r = 0;
        for (let k = 0; k < 5; k++) {
          const d = dt[k];
          let q = ph[k] + d;
          if (q >= 1) q -= 1;
          ph[k] = q;
          let x = 2 * q - 1 - blep(q, d);
          if (w > 0) {
            const q2 = q < 0.5 ? q + 0.5 : q - 0.5;
            x = x * (1 - w) + ((q < 0.5 ? 1 : -1) + blep(q, d) - blep(q2, d)) * 0.75 * w;
          }
          const pan = UNISON_PAN[k] * spread;
          l += x * (1 - pan);
          r += x * (1 + pan);
        }
        l = f[0].lp(l * 0.3); r = f[1].lp(r * 0.3);
        if (steep) { l = f[2].lp(l); r = f[3].lp(r); }

        if (this.gate-- > 0) {
          if (this.stage === 0) {
            this.amp += attack;
            if (this.amp >= 1) { this.amp = 1; this.stage = 1; }
          } else this.amp += (p.sustain - this.amp) * decay;
        } else this.amp *= release;
        this.env *= envDecay;
        const g = this.amp * this.vel * post;
        L[i] += sat(l * pre) * g;
        R[i] += sat(r * pre) * g;
      }
      if (this.gate <= 0 && this.amp < 2e-4) this.on = false;
      return this.on;
    }
  }

  class Poly {
    constructor(sr, steep) {
      this.steep = steep; // leads: four poles, pads: two
      this.voices = Array.from({ length: 10 }, () => new PolyVoice(sr));
      this.count = 0;
    }
    trigger(note, p) {
      let v = this.voices.find((x) => !x.on);
      if (!v) v = this.voices.reduce((a, b) => (b.age < a.age ? b : a)); // all busy: the oldest one
      v.age = ++this.count;
      v.start(note, p);
    }
    render(L, R, n, p, ctx) {
      let on = false;
      for (const v of this.voices) if (v.on && v.render(L, R, n, p, ctx, this.steep)) on = true;
      return on;
    }
    release() { for (const v of this.voices) v.gate = Math.min(v.gate, 0); }
  }

  class FxVoice {
    constructor(sr) { this.sr = sr; this.on = false; this.fl = new Svf(); this.fr = new Svf(); }
    start(note) {
      this.on = true;
      this.kind = note.degree;
      this.t = 0;
      this.len = Math.max(1, note.len);
      this.vel = 0.3 + 0.7 * note.vel;
      this.rootHz = note.rootHz;
      this.stepLen = note.stepLen;
      this.phase = 0; this.phase2 = 0; this.hold = 0.5; this.slot = -1; this.tick = 0; this.out = 1;
      this.fl.reset(); this.fr.reset();
    }
    render(L, R, n, p) {
      const { sr, len } = this;
      const kind = FX_KINDS[this.kind];
      for (let i = 0; i < n; i++, this.t++) {
        const x = Math.min(1, this.t / len);
        const secs = this.t / sr;
        const a = noise(), b = noise();
        let l = 0, r = 0;
        if (kind === "Impact") {
          const boom = Math.exp(-secs / 0.45), hiss = Math.exp(-secs / 0.3);
          this.phase += (34 + 110 * Math.exp(-secs / 0.05)) / sr;
          if (this.tick-- <= 0) { this.tick = CONTROL; const hz = 300 + 5000 * p.tone * hiss; this.fl.set(hz, 0.1, sr); this.fr.set(hz, 0.1, sr); }
          const s = sat(1.8 * Math.sin(TAU * this.phase)) * boom * 0.8;
          l = s + this.fl.lp(a) * hiss * 0.6; r = s + this.fr.lp(b) * hiss * 0.6;
          if (secs > 3) this.on = false;
        } else if (kind === "Zap") {
          const e = Math.exp(-secs / 0.035);
          this.phase += (60 + 5200 * p.tone * e * e) / sr;
          const s = Math.sin(TAU * this.phase + p.mix * 2 * Math.sin(TAU * this.phase * 0.5)) * Math.exp(-secs / 0.09) * 0.6;
          l = s; r = s;
          if (secs > 0.8) this.on = false;
        } else {
          const wob = 1 + 0.6 * p.wobble * Math.sin((TAU * this.t) / (this.stepLen * 2));
          if (this.tick-- <= 0) {
            this.tick = CONTROL;
            let hz;
            if (kind === "Riser") hz = 220 * Math.pow(2, 5.2 * x) * wob;
            else if (kind === "Downlifter") hz = 9000 * Math.pow(2, -5.5 * x) * wob;
            else if (kind === "Reverse") hz = 1200 * Math.pow(2, 2.6 * x);
            else { // Alien: a new random filter position on every step or half step
              const every = this.stepLen * (p.wobble > 0.5 ? 0.5 : 1);
              const slot = Math.floor(this.t / every);
              if (slot !== this.slot) { this.slot = slot; this.want = Math.abs(noise()); }
              this.hold += (this.want - this.hold) * 0.04;
              hz = 250 * Math.pow(2, 4.2 * this.hold);
            }
            const q = kind === "Alien" ? 0.5 + 0.48 * p.res : 0.9 * p.res;
            this.fl.set(hz * p.tone, q, sr);
            this.fr.set(hz * p.tone * 1.06, q, sr);
          }
          const up = kind === "Riser" ? x : kind === "Downlifter" ? 1 - x : 0;
          const hz = this.rootHz * (kind === "Alien" ? 1 : Math.pow(2, 1 + up));
          this.phase += hz / sr;
          if (this.phase >= 1) this.phase -= 1;
          this.phase2 += (hz * 1.007) / sr;
          if (this.phase2 >= 1) this.phase2 -= 1;
          const mix = kind === "Alien" ? 0.8 : kind === "Reverse" ? 0 : p.mix;
          l = this.fl.bp(a * (1 - mix) + (2 * this.phase - 1) * mix);
          r = this.fr.bp(b * (1 - mix) + (2 * this.phase2 - 1) * mix);
          let env;
          if (kind === "Riser") env = x * x * 1.1;
          else if (kind === "Downlifter") env = (1 - x) * (1 - x) * 1.1;
          else if (kind === "Reverse") env = Math.exp((x - 1) * 5) * 1.3;
          else env = Math.min(1, 8 * x, 8 * (1 - x)) * 1.2;
          l *= env; r *= env;
          if (this.t >= len) {
            this.out *= 0.995;
            l *= this.out; r *= this.out;
            if (this.out < 1e-3) this.on = false;
          }
        }
        if (this.t < 32) { l *= this.t / 32; r *= this.t / 32; }
        L[i] += l * this.vel;
        R[i] += r * this.vel;
        if (!this.on) break;
      }
      return this.on;
    }
  }

  class Fx {
    constructor(sr) { this.voices = Array.from({ length: 5 }, () => new FxVoice(sr)); this.next = 0; }
    trigger(note) {
      if (!FX_KINDS[note.degree]) return;
      let v = this.voices.find((x) => !x.on);
      if (!v) { v = this.voices[this.next]; this.next = (this.next + 1) % this.voices.length; }
      v.start(note);
    }
    render(L, R, n, p) {
      let on = false;
      for (const v of this.voices) if (v.on && v.render(L, R, n, p)) on = true;
      return on;
    }
    release() { for (const v of this.voices) if (v.len > v.t) { v.len = v.t + 1; } }
  }

  // ───────────── effects ─────────────

  /** Ping-pong delay in time with the song; each repeat loses some highs and lows. */
  class Delay {
    constructor(sr) {
      this.sr = sr;
      this.size = 1 << Math.ceil(Math.log2(sr * 3));
      this.a = new Float32Array(this.size);
      this.b = new Float32Array(this.size);
      this.w = 0;
      this.time = 0;
      this.la = 0; this.lb = 0; this.ha = 0; this.hb = 0;
    }
    process(inL, inR, outL, outR, n, samples, feedback) {
      const { a, b, size, sr } = this, mask = size - 1;
      const want = Math.min(size - 4, samples);
      if (!this.time) this.time = want;
      const lp = 1 - Math.exp((-TAU * 5200) / sr), hp = 1 - Math.exp((-TAU * 260) / sr);
      for (let i = 0; i < n; i++) {
        this.time += (want - this.time) * 0.0004;
        const pos = this.w - this.time + size, i0 = Math.floor(pos), fr = pos - i0;
        const da = a[i0 & mask] * (1 - fr) + a[(i0 + 1) & mask] * fr;
        const db = b[i0 & mask] * (1 - fr) + b[(i0 + 1) & mask] * fr;
        this.la += (da - this.la) * lp; this.ha += (this.la - this.ha) * hp;
        this.lb += (db - this.lb) * lp; this.hb += (this.lb - this.hb) * hp;
        const ya = this.la - this.ha, yb = this.lb - this.hb;
        a[this.w] = (inL[i] + inR[i]) * 0.5 + yb * feedback + 1e-18;
        b[this.w] = ya * feedback;
        this.w = (this.w + 1) & mask;
        outL[i] += ya + yb * 0.25;
        outR[i] += yb + ya * 0.25;
      }
    }
  }

  const REVERB_LINES = [1433, 1601, 1867, 2053, 2251, 2399, 2617, 2903];
  const DIFFUSERS = [142, 379, 107, 277];
  /** Hall: eight feedback delay lines mixed through a Hadamard matrix, with smearing all-passes in front. */
  class Reverb {
    constructor(sr) {
      const f = sr / 44100;
      this.sr = sr;
      this.lines = REVERB_LINES.map((n) => new Float32Array(Math.round(n * f * 1.25)));
      this.pos = new Int32Array(8);
      this.damp = new Float64Array(8);
      this.y = new Float64Array(8);
      this.ap = [0, 1].flatMap((side) => DIFFUSERS.map((n) => ({ buf: new Float32Array(Math.round((n + side * 13) * f)), i: 0 })));
      this.pre = [new Float32Array(Math.round(0.018 * sr)), new Float32Array(Math.round(0.018 * sr))];
      this.pi = 0;
      this.hl = 0; this.hr = 0;
    }
    smear(x, first) {
      for (let k = first; k < first + 4; k++) {
        const d = this.ap[k], y = d.buf[d.i];
        const v = x - 0.6 * y;
        d.buf[d.i] = v;
        x = y + 0.6 * v;
        if (++d.i === d.buf.length) d.i = 0;
      }
      return x;
    }
    process(inL, inR, outL, outR, n, seconds) {
      const { lines, pos, damp, y, sr, pre } = this;
      if (this.seconds !== seconds) {
        this.seconds = seconds;
        this.g = lines.map((line) => Math.pow(10, (-3 * line.length) / (sr * seconds)));
      }
      const { g } = this;
      const lp = 1 - Math.exp((-TAU * 6000) / sr), hp = 1 - Math.exp((-TAU * 220) / sr);
      for (let i = 0; i < n; i++) {
        let l = pre[0][this.pi], r = pre[1][this.pi];
        pre[0][this.pi] = inL[i]; pre[1][this.pi] = inR[i];
        if (++this.pi === pre[0].length) this.pi = 0;
        this.hl += (l - this.hl) * hp; this.hr += (r - this.hr) * hp;
        l = this.smear(l - this.hl, 0) + 1e-18; r = this.smear(r - this.hr, 4) + 1e-18;
        for (let k = 0; k < 8; k++) {
          damp[k] += (lines[k][pos[k]] - damp[k]) * lp;
          y[k] = damp[k] * g[k];
        }
        outL[i] += (y[0] - y[2] + y[4] - y[6]) * 0.6;
        outR[i] += (y[1] - y[3] + y[5] - y[7]) * 0.6;
        // Fast Hadamard transform, scaled to keep the energy.
        for (let s = 1; s < 8; s <<= 1) {
          for (let k = 0; k < 8; k++) if (!(k & s)) { const u = y[k], v = y[k + s]; y[k] = u + v; y[k + s] = u - v; }
        }
        for (let k = 0; k < 8; k++) {
          lines[k][pos[k]] = y[k] * 0.35355339 + (k & 1 ? r : l) * 0.35;
          if (++pos[k] === lines[k].length) pos[k] = 0;
        }
      }
    }
  }

  const CEILING = 0.966; // -0.3 dBFS
  /** Look-ahead limiter: the gain has already come down when a peak arrives, so nothing ever passes the ceiling. */
  class Limiter {
    constructor(sr) {
      this.n = Math.round(0.0015 * sr); // look-ahead, also the engine's latency
      this.l = new Float32Array(this.n); this.r = new Float32Array(this.n);
      this.need = new Float32Array(this.n).fill(1); // gain each sample in the window needs
      this.box = new Float32Array(this.n).fill(1); // the last n minima; their mean is the gain
      this.sum = this.n;
      this.i = 0;
      this.held = 1;
      this.release = 1 - fall(0.09, sr);
      this.reduction = 1;
    }
    process(L, R, off, n) {
      for (let i = off; i < off + n; i++) {
        const peak = Math.max(Math.abs(L[i]), Math.abs(R[i]));
        const need = peak > CEILING ? CEILING / peak : 1;
        this.need[this.i] = need;
        if (need <= this.held) { this.held = need; this.low = this.n + 1; }
        else if (--this.low <= 0) {
          // The minimum has left the window: find the next one, and let the gain rise slowly towards it.
          let min = 1;
          for (let k = 0; k < this.n; k++) if (this.need[k] < min) min = this.need[k];
          this.held = Math.min(min, this.held + (1 - this.held) * this.release);
          this.low = 1;
        }
        this.sum += this.held - this.box[this.i];
        this.box[this.i] = this.held;
        const l = this.l[this.i], r = this.r[this.i];
        this.l[this.i] = L[i]; this.r[this.i] = R[i];
        if (++this.i === this.n) {
          this.i = 0;
          this.sum = 0; // recount now and then: rounding errors would add up
          for (let k = 0; k < this.n; k++) this.sum += this.box[k];
        }
        const g = this.sum / this.n;
        if (g < this.reduction) this.reduction = g;
        L[i] = Math.max(-CEILING, Math.min(CEILING, l * g));
        R[i] = Math.max(-CEILING, Math.min(CEILING, r * g));
      }
    }
  }

  const VOCAL_GAIN = 3.4; // makes up for the compressor

  /** Recorded vocals: plays one recording at a time, through its own echo, which rings on after the voice has ended. */
  class Vocal {
    constructor(sr) {
      this.sr = sr;
      this.samples = []; // { data: Float32Array, rate }, by row of the piano roll
      this.playing = []; // the recording that plays, and the one before while it fades out
      this.echo = new Delay(sr);
      this.low = new Svf(); this.high = new Svf();
      this.dry = new Float32Array(BLOCK); this.send = new Float32Array(BLOCK);
      this.el = new Float32Array(BLOCK); this.er = new Float32Array(BLOCK);
      this.silent = 0; // samples since the echo was last heard
      this.level = 0; // peak of the voice in this block, without echo
      this.env = 0;
    }
    trigger(note) {
      const sample = this.samples[note.degree];
      if (!sample) return;
      this.release();
      this.playing.push({ data: sample.data, step: sample.rate / this.sr, pos: 0, gate: note.len, amp: 0, vel: 0.4 + 0.6 * note.vel });
      this.silent = 0;
    }
    release() { for (const v of this.playing) v.gate = 0; }
    render(L, R, n, p, ctx) {
      const { sr, dry, send, el, er } = this;
      dry.fill(0, 0, n); el.fill(0, 0, n); er.fill(0, 0, n);
      const fade = 1 - fall(0.004, sr);
      for (const v of this.playing) {
        const { data } = v, end = data.length - 3;
        for (let i = 0; i < n; i++) {
          v.amp += ((v.gate-- > 0 ? 1 : 0) - v.amp) * fade;
          if (v.pos >= end) { v.gate = v.amp = 0; break; }
          // Between the samples of the recording: a curve through the four nearest ones.
          const k = Math.floor(v.pos), f = v.pos - k;
          const a = k ? data[k - 1] : 0, b = data[k], c = data[k + 1], d = data[k + 2];
          dry[i] += (b + 0.5 * f * (c - a + f * (2 * a - 5 * b + 4 * c - d + f * (3 * (b - c) + d - a)))) * v.amp * v.vel;
          v.pos += v.step;
        }
      }
      if (this.playing.some((v) => v.gate <= 0 && v.amp < 1e-3)) this.playing = this.playing.filter((v) => v.gate > 0 || v.amp >= 1e-3);
      this.low.set(p.low, 0.25, sr);
      this.high.set(p.high, 0.25, sr);
      const pre = 1 + 9 * p.drive * p.drive, post = 1 / (1 + 2.2 * p.drive);
      const attack = 1 - fall(0.003, sr), release = 1 - fall(0.12, sr);
      let peak = 0;
      for (let i = 0; i < n; i++) {
        let x = this.high.lp(this.low.hp(dry[i]));
        // Compressor: quiet syllables have to stand up to the music as well as loud ones.
        const a = Math.abs(x);
        this.env += (a - this.env) * (a > this.env ? attack : release);
        x *= VOCAL_GAIN * (this.env > 0.12 ? Math.pow(0.12 / this.env, 0.7) : 1);
        if (p.drive > 0) x = sat(x * pre) * post;
        dry[i] = x;
        send[i] = x * p.echo;
        if (Math.abs(x) > peak) peak = Math.abs(x);
      }
      this.level = peak;
      const time = ctx.stepLen * p.echoTime;
      this.echo.process(send, send, el, er, n, time, p.repeats);
      let heard = 0;
      for (let i = 0; i < n; i++) {
        L[i] += dry[i] + el[i];
        R[i] += dry[i] + er[i];
        heard = Math.max(heard, Math.abs(el[i]), Math.abs(er[i]));
      }
      this.silent = heard > 1e-4 || peak > 1e-4 ? 0 : this.silent + n;
      return this.playing.length > 0 || this.silent < 2 * time + 0.1 * sr;
    }
  }

  // ───────────── sequencer and mixer ─────────────

  const TRANCE_GATE = [1, 0, 1, 1, 0, 1, 1, 0, 1, 0, 1, 1, 0, 1, 1, 1];

  /** A pattern as the sequencer reads it: for each step, the notes that start there. */
  function compile(pattern) {
    const steps = Array.from({ length: pattern.bars * STEPS_PER_BAR }, () => null);
    for (const n of pattern.notes) {
      if (n.s >= steps.length) continue;
      (steps[n.s] ??= []).push({ degree: n.d ?? 0, len: n.l ?? 1, vel: n.v ?? 0.8, slide: Boolean(n.g), tied: false });
    }
    // The note before a slide must still sound when the slide begins.
    steps.forEach((notes, s) => notes?.forEach((n) => {
      n.tied = Boolean(steps[(s + n.len) % steps.length]?.some((m) => m.slide));
    }));
    return steps;
  }

  class Channel {
    constructor(def, sr) {
      this.def = def;
      this.id = def.id;
      this.voice = def.type === "kick" ? new Kick(sr) : def.type === "clap" ? new Clap(sr) : def.type === "hat" ? new Hat(sr)
        : def.type === "perc" ? new Perc(sr) : def.type === "mono" ? new Mono(sr, def.id === "bass")
          : def.type === "poly" ? new Poly(sr, def.id !== "pad") : def.type === "vocal" ? new Vocal(sr) : new Fx(sr);
      this.synth = def.type === "mono" || def.type === "poly"; // filter moves act on the instrument's own cutoff
      this.gated = def.type === "poly" || def.type === "vocal"; // has a trance gate
      this.yields = this.synth && def.id !== "bass"; // gets quieter while the vocals speak
      this.patterns = [];
      this.params = {};
      this.strip = {};
      this.gain = 0;
      this.panL = 1; this.panR = 1;
      this.audible = true;
      this.sounding = false;
      this.gate = 1; this.gateWant = 1;
      this.fl = new Svf(); this.fr = new Svf();
      this.ctx = { sweep: 1, lfo: 0, stepLen: 0 };
      this.peak = 0;
    }
    set(data) {
      this.params = data.params;
      this.strip = data;
      const x = ((data.pan + 1) * Math.PI) / 4;
      this.panL = Math.cos(x) * Math.SQRT2;
      this.panR = Math.sin(x) * Math.SQRT2;
    }
  }

  class Engine {
    constructor(sampleRate) {
      this.sr = sampleRate;
      this.channels = CHANNELS.map((def) => new Channel(def, sampleRate));
      this.byId = Object.fromEntries(this.channels.map((c) => [c.id, c]));
      this.delay = new Delay(sampleRate);
      this.reverb = new Reverb(sampleRate);
      this.limiter = new Limiter(sampleRate);
      const buf = () => new Float32Array(BLOCK);
      this.tmpL = buf(); this.tmpR = buf();
      this.dl = buf(); this.dr = buf(); this.rl = buf(); this.rr = buf(); this.busL = buf(); this.busR = buf();
      this.playing = false;
      this.pos = 0; // the step that comes next, counted from the start of the song
      this.now = 0; // the step that sounds now
      this.wait = 0; // samples until `pos`
      this.elapsed = 0; // steps since playback started, for the LFOs
      this.duckT = 1e9; // samples since the last kick
      this.speech = 0; // how loud the vocals are just now, 0..1
      this.loopId = null;
      this.queued = null; // jump to this step at the next bar
      this.only = null; // render a single channel, without the master (stems)
      this.dcL = 0; this.dcR = 0;
      this.peakL = 0; this.peakR = 0;
      this.vol = null;
      this.sections = []; this.starts = [0];
    }

    get latency() { return this.only ? 0 : this.limiter.n; }
    get length() { return this.starts[this.starts.length - 1]; }
    get stepLen() { return (60 / this.song.bpm / 4) * this.sr; }

    // ── song data: everything at once, or only the part that changed ──

    setSong(song) {
      this.setGlobals(song);
      for (const c of this.channels) this.setChannel(c.id, song.channels[c.id]);
      this.setSections(song.sections);
    }
    setGlobals({ bpm, swing, key, scale, mix }) {
      this.song = { bpm, swing, key, scale, mix };
      this.rootHz = midiHz(rootMidi(key));
    }
    setChannel(id, data) {
      const c = this.byId[id];
      c.set(data);
      if (data.patterns) c.patterns = data.patterns.map(compile);
      this.updateAudible();
    }
    /** The recordings, in the order of the rows: [{ data, rate }]. */
    setSamples(samples) { this.byId.vocal.voice.samples = samples; }
    setPattern(id, index, pattern) { this.byId[id].patterns[index] = compile(pattern); }
    setSections(sections) {
      // Stay in the section that is playing, also when others move or change their length.
      const old = this.sections[this.sectionAt(this.pos)];
      const into = old ? this.pos - this.starts[this.sectionAt(this.pos)] : 0;
      this.sections = sections;
      this.starts = [0];
      for (const s of sections) this.starts.push(this.starts[this.starts.length - 1] + s.bars * STEPS_PER_BAR);
      const i = old ? sections.findIndex((s) => s.id === old.id) : -1;
      if (i >= 0) this.pos = this.starts[i] + (into % (sections[i].bars * STEPS_PER_BAR));
      else if (this.pos >= this.length) this.pos = 0;
      this.queued = null;
    }
    updateAudible() {
      const solo = this.channels.some((c) => c.strip.solo);
      for (const c of this.channels) {
        c.audible = !c.strip.mute && (!solo || c.strip.solo) && (!this.only || this.only === c.id);
        c.keys = !c.strip.mute && (!solo || c.strip.solo); // heard in the mix: a muted kick doesn't duck the others
      }
    }

    // ── transport ──

    sectionAt(step) {
      for (let i = 0; i < this.sections.length; i++) if (step < this.starts[i + 1]) return i;
      return this.sections.length - 1;
    }
    play(step = 0) {
      this.pos = Math.max(0, Math.min(this.length - 1, step));
      this.now = this.pos;
      this.wait = 0;
      this.elapsed = 0;
      this.queued = null;
      this.playing = true;
      this.release();
      this.chase();
    }
    stop() {
      this.playing = false;
      this.release();
    }
    release() {
      for (const c of this.channels) {
        c.voice.release?.();
        if (c.voice.gate > 0) c.voice.gate = 0;
      }
    }
    /** Playback at `step`: at once when stopped, at the next bar while playing. */
    jump(step) {
      if (this.playing) this.queued = step;
      else this.pos = step;
    }

    /** Starting in the middle of a pattern: bring in the chords that would already be sounding. */
    chase() {
      const si = this.sectionAt(this.pos), section = this.sections[si];
      const into = this.pos - this.starts[si];
      for (const c of this.channels) {
        if (c.def.type !== "poly") continue;
        const steps = c.patterns[section?.cells[c.id]?.p];
        if (!steps) continue;
        const at = into % steps.length;
        for (let back = 1; back <= at; back++) {
          for (const n of steps[at - back] ?? []) if (n.len > back) this.trigger(c, n, n.len - back);
        }
      }
    }

    trigger(c, n, len) {
      const step = this.stepLen;
      const mono = c.def.type === "mono";
      const samples = mono ? (n.tied ? len * step + 64 : Math.max(0.15, len - 1 + c.params.gate) * step) : len * step * (c.def.type === "poly" ? 0.96 : 1);
      if (c.id === "kick" && c.keys) this.duckT = 0;
      c.voice.trigger({
        hz: c.def.kind === "notes" ? midiHz(degreeMidi(this.song, n.degree, c.def.octave)) : 0,
        rootHz: this.rootHz * Math.pow(2, c.def.octave ?? 0), stepLen: step,
        len: Math.round(samples), vel: n.vel, slide: n.slide, degree: n.degree,
      }, c.params, this.rootHz);
      c.sounding = true;
    }

    /** Lets you hear one note while editing. */
    preview(id, degree, len = 2, vel = 0.8) {
      const c = this.byId[id];
      this.trigger(c, { degree, vel, slide: false, tied: false }, len);
    }

    tick() {
      const barStart = this.pos % STEPS_PER_BAR === 0;
      const loop = this.loopId === null ? -1 : this.sections.findIndex((s) => s.id === this.loopId);
      if (loop >= 0) {
        const outside = this.pos < this.starts[loop] || this.pos >= this.starts[loop + 1];
        // Leaving the section, or another one was picked: go there, but only on a bar line.
        if (outside && (barStart || this.pos >= this.length)) this.pos = this.starts[loop];
      } else if (this.queued !== null && barStart) this.pos = this.queued;
      if (barStart) this.queued = null;
      if (this.pos >= this.length) {
        this.playing = false;
        this.ended = true;
        return;
      }
      const si = this.sectionAt(this.pos), section = this.sections[si];
      const into = this.pos - this.starts[si], left = this.starts[si + 1] - this.pos;
      this.now = this.pos;
      for (const c of this.channels) {
        c.gateWant = TRANCE_GATE[into % 16];
        const cell = section.cells[c.id];
        const steps = cell && c.patterns[cell.p];
        const notes = steps?.[into % steps.length];
        if (notes) for (const n of notes) this.trigger(c, n, Math.min(n.len, left));
      }
      const even = this.pos % 2 === 0;
      this.wait += this.stepLen * (even ? 1 + this.song.swing * 0.5 : 1 - this.song.swing * 0.5);
      this.elapsed++;
      this.pos++;
    }

    // ── audio ──

    process(outL, outR, frames) {
      let i = 0;
      while (i < frames) {
        if (this.playing && this.wait <= 0) {
          this.tick();
          continue;
        }
        let n = Math.min(BLOCK, frames - i);
        if (this.playing) n = Math.min(n, Math.max(1, Math.ceil(this.wait)));
        this.render(outL, outR, i, n);
        if (this.playing) this.wait -= n;
        i += n;
      }
    }

    render(outL, outR, off, n) {
      const { tmpL, tmpR, dl, dr, rl, rr, busL, busR, song, sr } = this;
      const stepLen = this.stepLen;
      for (const b of [dl, dr, rl, rr, busL, busR]) b.fill(0, 0, n);

      // Position inside the section, for filter moves, and the running step count, for the LFOs.
      const si = this.sectionAt(this.now), section = this.sections[si];
      const frac = Math.min(1, Math.max(0, 1 - this.wait / stepLen));
      const through = this.playing && section
        ? Math.min(1, Math.max(0, (this.now + frac - this.starts[si]) / (section.bars * STEPS_PER_BAR))) : 1;
      const clock = this.playing ? this.elapsed - 1 + frac : (this.elapsed += n / stepLen);

      const duckLen = 1.7 * stepLen; // back to full level shortly before the third sixteenth
      const smooth = 1 - fall(0.006, sr), gateSmooth = 1 - fall(0.004, sr);

      for (const c of this.channels) {
        if (c.id === "vocal" && !c.sounding) c.voice.level = 0;
        // Channels that are not wanted are skipped, except the vocals: how loud they are matters to the others.
        if (!c.sounding || (this.only && !c.audible && c.id !== "vocal")) { c.gain = c.audible ? c.strip.volume : 0; continue; }
        tmpL.fill(0, 0, n); tmpR.fill(0, 0, n);
        const move = this.playing ? section?.cells[c.id]?.f ?? 0 : 0;
        const open = move > 0 ? through : move < 0 ? 1 - through : 1; // 0 = closed, 1 = open
        c.ctx.sweep = c.synth && move ? Math.pow(2, -5 * (1 - open)) : 1;
        c.ctx.stepLen = stepLen;
        if (c.params.lfo) c.ctx.lfo = Math.sin((TAU * clock) / c.params.lfoRate);
        c.sounding = c.voice.render(tmpL, tmpR, n, c.params, c.ctx);
        if (!c.synth && move) {
          const hz = 140 * Math.pow(2, 7.1 * open);
          c.fl.set(hz, 0.25, sr); c.fr.set(hz, 0.25, sr);
          for (let i = 0; i < n; i++) { tmpL[i] = c.fl.lp(tmpL[i]); tmpR[i] = c.fr.lp(tmpR[i]); }
        }

        const s = c.strip, want = (c.audible ? s.volume : 0) * (c.yields ? 1 - this.byId.vocal.params.room * this.speech : 1);
        const gateDepth = c.gated ? c.params.gate : 0;
        let peak = 0;
        for (let i = 0; i < n; i++) {
          c.gain += (want - c.gain) * smooth;
          let g = c.gain;
          if (s.duck > 0) {
            const x = (this.duckT + i) / duckLen;
            if (x < 1) g *= 1 - s.duck * (1 - x * x * (3 - 2 * x));
          }
          if (gateDepth) {
            c.gate += (c.gateWant - c.gate) * gateSmooth;
            if (this.playing) g *= 1 - gateDepth * (1 - c.gate);
          }
          const l = tmpL[i] * g * c.panL, r = tmpR[i] * g * c.panR;
          const a = Math.abs(l) > Math.abs(r) ? Math.abs(l) : Math.abs(r);
          if (a > peak) peak = a;
          busL[i] += l; busR[i] += r;
          dl[i] += l * s.delay; dr[i] += r * s.delay;
          rl[i] += l * s.reverb; rr[i] += r * s.reverb;
        }
        if (peak > c.peak) c.peak = peak;
      }
      this.duckT += n;
      const vocal = this.byId.vocal, spoken = vocal.keys && vocal.strip.volume > 0 ? Math.min(1, vocal.voice.level * 3) : 0;
      this.speech += (spoken - this.speech) * (1 - Math.pow(fall(spoken > this.speech ? 0.015 : 0.3, sr), n));

      this.delay.process(dl, dr, busL, busR, n, stepLen * song.mix.delaySteps, song.mix.feedback);
      this.reverb.process(rl, rr, busL, busR, n, song.mix.reverbTime);

      if (this.only) {
        for (let i = 0; i < n; i++) { outL[off + i] = busL[i] * 0.5; outR[off + i] = busR[i] * 0.5; }
        return;
      }
      const d = song.mix.drive, pre = 0.5 + 0.9 * d, mix = Math.min(1, 0.35 + d);
      this.vol ??= song.mix.volume;
      for (let i = 0; i < n; i++) {
        this.dcL += (busL[i] - this.dcL) * 0.0025; this.dcR += (busR[i] - this.dcR) * 0.0025;
        const l = (busL[i] - this.dcL) * pre, r = (busR[i] - this.dcR) * pre;
        this.vol += (song.mix.volume - this.vol) * smooth;
        outL[off + i] = (l * (1 - mix) + sat(l) * mix) * this.vol;
        outR[off + i] = (r * (1 - mix) + sat(r) * mix) * this.vol;
      }
      this.limiter.process(outL, outR, off, n);
      for (let i = off; i < off + n; i++) {
        const l = Math.abs(outL[i]), r = Math.abs(outR[i]);
        if (l > this.peakL) this.peakL = l;
        if (r > this.peakR) this.peakR = r;
      }
    }

    /** Position and levels for the page; levels are the peaks since the last call. */
    status() {
      const frac = this.playing ? Math.min(1, Math.max(0, 1 - this.wait / this.stepLen)) : 0;
      const out = {
        playing: this.playing, ended: Boolean(this.ended), step: this.now + frac,
        level: [this.peakL, this.peakR], limit: this.limiter.reduction, peaks: this.channels.map((c) => c.peak),
      };
      this.ended = false;
      this.peakL = this.peakR = 0;
      this.limiter.reduction = 1;
      for (const c of this.channels) c.peak = 0;
      return out;
    }

    /** Messages from the page: { type, ... }. */
    handle(m) {
      switch (m.type) {
        case "song": return this.setSong(m.song);
        case "globals": return this.setGlobals(m.song);
        case "channel": return this.setChannel(m.id, m.data);
        case "pattern": return this.setPattern(m.id, m.index, m.pattern);
        case "samples": return this.setSamples(m.samples);
        case "sections": return this.setSections(m.sections);
        case "loop": this.loopId = m.id; return undefined;
        case "play": return this.play(m.step);
        case "stop": return this.stop();
        case "jump": return this.jump(m.step);
        case "preview": return this.preview(m.id, m.degree, m.len, m.vel);
        default: return undefined;
      }
    }
  }

  const api = { BLOCK, CHANNELS, FX_KINDS, PARAMS, SCALES, NOTE_NAMES, STEPS_PER_BAR, Engine, degreeMidi, rootMidi, midiHz };
  root.TranceEngine = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  // ───────────── live playback ─────────────

  if (typeof registerProcessor === "function") {
    registerProcessor("trance-engine", class extends AudioWorkletProcessor {
      constructor() {
        super();
        this.engine = new Engine(sampleRate);
        this.frames = 0;
        this.port.onmessage = (e) => this.engine.handle(e.data);
      }
      process(inputs, [[left, right]]) {
        if (!this.engine.song) return true;
        this.engine.process(left, right ?? left, left.length);
        this.frames += left.length;
        if (this.frames >= 1024) {
          this.frames = 0;
          this.port.postMessage(this.engine.status());
        }
        return true;
      }
    });
  }
})(globalThis);
