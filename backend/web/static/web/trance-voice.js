"use strict";
// Trance studio, voice effects: turns a short recording into another kind of voice, in the browser and in well under a
// second. Runs in the page and in Node (web/tests); no DOM. Works on mono samples at RATE.
//
// The voice is cut into grains of two pitch periods and put together again (PSOLA). Setting the grains closer together
// raises the pitch, playing each grain faster makes the speaker's vocal tract sound smaller, and walking through the
// grains faster or slower changes the tempo: three things a plain change of speed would mix up.

(function (root) {
  const RATE = 32000;
  const MAX_SECONDS = 10;
  const HOP = 160; // 5 ms: spacing of the pitch track and of unvoiced grains
  const DOWN = 2; // the pitch is tracked at half the rate
  const LOW_HZ = 65, HIGH_HZ = 500;

  // hz: the pitch the voice is moved to. size: vocal tract, > 1 = smaller; used when the speaker comes from the other
  // side of 165 Hz (roughly between typical male and female voices). ai: done by the voice service.
  const VOICES = {
    original: { name: "Original" },
    woman: { name: "Woman", hz: 210, size: 1.17, from: "low" },
    man: { name: "Man", hz: 112, size: 0.86, from: "high" },
    pixie: { name: "Pixie", hz: 330, size: 1.35 },
    giant: { name: "Giant", hz: 80, size: 0.82 },
    robot: { name: "Robot" },
    tuned: { name: "Tuned to the key" },
    whisper: { name: "Whisper" },
    kerstin: { name: "Kerstin (AI, female)", ai: true },
    thorsten: { name: "Thorsten (AI, male)", ai: true },
  };

  /** Cuts silence off both ends, removes rumble and brings the recording to a common loudness. */
  function prepare(input) {
    const x = Float32Array.from(input);
    let dc = 0;
    for (let i = 0; i < x.length; i++) { dc += (x[i] - dc) * 0.012; x[i] -= dc; } // about 60 Hz
    const frame = RATE / 100, levels = [];
    for (let i = 0; i + frame <= x.length; i += frame) {
      let sum = 0;
      for (let k = i; k < i + frame; k++) sum += x[k] * x[k];
      levels.push(Math.sqrt(sum / frame));
    }
    const loudest = Math.max(0, ...levels);
    if (loudest < 0.002) throw new Error("The recording is silent.");
    const floor = Math.max(loudest * 0.04, 0.0008); // -28 dB below the loudest syllable
    const first = levels.findIndex((l) => l > floor), last = levels.findLastIndex((l) => l > floor);
    const from = Math.max(0, (first - 2) * frame), to = Math.min(x.length, (last + 8) * frame, from + MAX_SECONDS * RATE);
    const out = x.slice(from, to);
    if (out.length < RATE * 0.1) throw new Error("The recording is too short.");

    // Loudness of the spoken parts, not of the pauses between them.
    const spoken = levels.slice(first, last + 1).filter((l) => l > loudest * 0.15);
    const loudness = Math.sqrt(spoken.reduce((sum, l) => sum + l * l, 0) / spoken.length);
    return level(out, 0.16 / loudness);
  }

  /** Applies a gain; peaks are rounded off instead of cut. Short fades keep both ends from clicking. */
  function level(x, gain) {
    const fadeIn = RATE * 0.004, fadeOut = RATE * 0.03;
    for (let i = 0; i < x.length; i++) {
      const v = x[i] * gain, a = Math.abs(v);
      x[i] = (a > 0.6 ? Math.sign(v) * (0.6 + 0.38 * Math.tanh((a - 0.6) / 0.38)) : v)
        * Math.min(1, i / fadeIn, (x.length - 1 - i) / fadeOut);
    }
    return x;
  }

  const rms = (x) => Math.sqrt(x.reduce((sum, v) => sum + v * v, 0) / Math.max(1, x.length));
  const median = (list) => [...list].sort((a, b) => a - b)[list.length >> 1];

  /** Pitch in Hz every HOP samples; 0 where there is none (s, f, sh, pauses). */
  function pitchTrack(x) {
    const sr = RATE / DOWN, y = new Float32Array(Math.floor(x.length / DOWN));
    let lp = 0;
    for (let i = 0; i < y.length; i++) { lp += ((x[2 * i] + x[2 * i + 1]) / 2 - lp) * 0.35; y[i] = lp; } // about 1.1 kHz
    const lagMin = Math.floor(sr / HIGH_HZ), lagMax = Math.ceil(sr / LOW_HZ), size = Math.round(sr * 0.025);
    const loud = rms(y);
    const energy = new Float64Array(y.length + 1);
    for (let i = 0; i < y.length; i++) energy[i + 1] = energy[i] + y[i] * y[i];
    const raw = [], c = new Float32Array(lagMax + 2);
    for (let t = 0; t < x.length; t += HOP) {
      const at = Math.round(t / DOWN - (size + lagMax / 2) / 2);
      raw.push(0);
      if (at < 0 || at + size + lagMax + 1 >= y.length) continue;
      const own = energy[at + size] - energy[at];
      if (Math.sqrt(own / size) < loud * 0.12) continue;
      let best = 0;
      for (let lag = lagMin - 1; lag <= lagMax + 1; lag++) {
        let sum = 0;
        for (let i = at; i < at + size; i++) sum += y[i] * y[i + lag];
        c[lag] = sum / Math.sqrt(own * (energy[at + lag + size] - energy[at + lag]) + 1e-12);
        if (c[lag] > best) best = c[lag];
      }
      if (best < 0.6) continue;
      // The first peak that is nearly as good as the best one: later ones are multiples of the period.
      for (let lag = lagMin; lag <= lagMax; lag++) {
        if (c[lag] > 0.88 * best && c[lag] >= c[lag - 1] && c[lag] >= c[lag + 1]) {
          const curve = c[lag - 1] - 2 * c[lag] + c[lag + 1];
          raw[raw.length - 1] = sr / (lag + (curve ? (c[lag - 1] - c[lag + 1]) / (2 * curve) : 0));
          break;
        }
      }
    }
    // Single outliers disappear, gaps of one or two frames are closed.
    return raw.map((_, i) => median(raw.slice(Math.max(0, i - 2), i + 3)));
  }

  /** Grain centres: { t, period, hz (0 = unvoiced) }. In voiced parts one per period, on the peak of the wave. */
  function pitchMarks(x, track) {
    const at = (t) => track[Math.min(track.length - 1, Math.max(0, Math.round(t / HOP)))];
    // Speech waves lean to one side; the peaks on that side are the sharp ones.
    let skew = 0;
    for (let i = 0; i < x.length; i++) skew += x[i] * x[i] * x[i];
    const sign = skew < 0 ? -1 : 1;
    const peak = (from, to) => {
      let best = Math.max(0, Math.round(from));
      for (let i = best; i < Math.min(x.length, to); i++) if (x[i] * sign > x[best] * sign) best = i;
      return best;
    };
    const marks = [];
    let t = 0, voiced = false;
    while (t < x.length) {
      const hz = at(t);
      if (!hz) {
        marks.push({ t, period: HOP, hz: 0 });
        voiced = false;
        t += HOP;
        continue;
      }
      const period = RATE / hz;
      t = voiced ? peak(t - 0.15 * period, t + 0.15 * period) : peak(t, t + period);
      marks.push({ t, period, hz });
      voiced = true;
      t += period;
    }
    return marks;
  }

  /** Puts the grains together again. target(hz) = new pitch, size = formant factor, speed = tempo. */
  function resynthesize(x, marks, target, size, speed) {
    const length = Math.round(x.length / speed);
    const out = new Float32Array(length), weight = new Float32Array(length);
    let k = 0, last = -1, flip = false;
    for (let u = 0; u < length;) {
      const from = u * speed;
      while (k + 1 < marks.length && Math.abs(marks[k + 1].t - from) <= Math.abs(marks[k].t - from)) k++;
      const m = marks[k];
      const half = Math.max(24, m.period / size);
      const step = m.hz ? RATE / target(m.hz) : HOP;
      // The same bit of noise twice in a row would buzz: every other time it runs backwards.
      flip = !m.hz && k === last && !flip;
      last = k;
      const centre = Math.floor(u), frac = u - centre, dir = flip ? -size : size;
      for (let j = Math.ceil(-half); j <= half; j++) {
        const i = centre + j;
        if (i < 0 || i >= length) continue;
        const pos = m.t + (j - frac) * dir, p = Math.floor(pos);
        if (p < 0 || p + 1 >= x.length) continue;
        const w = 0.5 + 0.5 * Math.cos((Math.PI * Math.min(half, Math.abs(j - frac))) / half);
        out[i] += (x[p] + (x[p + 1] - x[p]) * (pos - p)) * w;
        weight[i] += w;
      }
      u += step;
    }
    for (let i = 0; i < length; i++) out[i] /= Math.max(0.6, weight[i]);
    return out;
  }

  /** Whispering: the shape of the vocal tract stays (linear prediction), the voice itself becomes noise. */
  function whisper(x) {
    const order = 34, hop = RATE / 100, size = hop * 3;
    const window = Float64Array.from({ length: size }, (_, i) => 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / size));
    const out = new Float32Array(x.length);
    let seed = 1;
    const noise = () => { seed = (Math.imul(seed, 1103515245) + 12345) >>> 0; return seed / 2 ** 31 - 1; };
    const frame = new Float64Array(size), y = new Float64Array(size);
    for (let at = -hop; at < x.length; at += hop) {
      let energy = 0;
      for (let i = 0; i < size; i++) {
        const now = x[at + i] ?? 0;
        energy += now * now;
        frame[i] = (now - 0.95 * (x[at + i - 1] ?? 0)) * window[i];
      }
      if (energy / size < 1e-8) continue;
      const r = Array.from({ length: order + 1 }, (_, lag) => {
        let sum = 0;
        for (let i = lag; i < size; i++) sum += frame[i] * frame[i - lag];
        return sum;
      });
      r[0] = r[0] * 1.0005 + 1e-9;
      const a = new Float64Array(order + 1); // Levinson-Durbin
      a[0] = 1;
      let error = r[0];
      for (let i = 1; i <= order; i++) {
        let k = r[i];
        for (let j = 1; j < i; j++) k += a[j] * r[i - j];
        k = -k / error;
        const old = a.slice();
        for (let j = 1; j < i; j++) a[j] = old[j] + k * old[i - j];
        a[i] = k;
        error *= 1 - k * k;
      }
      let power = 0;
      for (let i = 0; i < size; i++) {
        let v = noise();
        for (let j = 1; j <= order && j <= i; j++) v -= a[j] * y[i - j];
        y[i] = v;
      }
      // No de-emphasis: whispering is brighter than speaking.
      for (let i = 0; i < size; i++) power += y[i] * y[i];
      const gain = Math.sqrt(energy / (power + 1e-12)) / 1.5;
      for (let i = 0; i < size; i++) if (at + i >= 0 && at + i < x.length) out[at + i] += y[i] * window[i] * gain;
    }
    return out;
  }

  /**
   * The recording as another voice. settings: { voice, pitch (semitones), size (0.7-1.4), speed (0.5-1.6) };
   * music: { rootHz, scaleHz: every note of the scale }, for the voices that follow the song's key.
   */
  function shape(x, { voice = "original", pitch = 0, size = 1, speed = 1 }, { rootHz = 110, scaleHz = [] } = {}) {
    if ((voice === "original" || VOICES[voice].ai) && !pitch && size === 1 && speed === 1) return x;
    const track = pitchTrack(x), voicedFrames = track.filter(Boolean);
    const own = voicedFrames.length ? median(voicedFrames) : 150;
    const v = VOICES[voice];
    const shift = Math.pow(2, pitch / 12);
    let target = (hz) => hz * shift, formants = size;
    if (v.hz) {
      // A voice that is already where it should go is left mostly alone.
      const other = !v.from || (v.from === "low" ? own < 165 : own > 165);
      const move = (other ? v.hz / own : 1) * shift;
      target = (hz) => hz * move;
      if (other) formants *= v.size;
    } else if (voice === "robot") {
      target = () => rootHz * shift;
    } else if (voice === "tuned" && scaleHz.length) {
      target = (hz) => scaleHz.reduce((a, b) => (Math.abs(Math.log(b / hz)) < Math.abs(Math.log(a / hz)) ? b : a)) * shift;
    }
    const limited = (hz) => Math.min(900, Math.max(40, target(hz)));
    let out = resynthesize(x, pitchMarks(x, track), limited, formants, speed);
    if (voice === "whisper") out = whisper(out);
    return level(out, rms(x) / Math.max(1e-4, rms(out)));
  }

  /** 16-bit WAV, for the voice service. */
  function toWav(x) {
    const view = new DataView(new ArrayBuffer(44 + x.length * 2));
    const text = (offset, s) => [...s].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
    text(0, "RIFF");
    view.setUint32(4, 36 + x.length * 2, true);
    text(8, "WAVEfmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, RATE, true);
    view.setUint32(28, RATE * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    text(36, "data");
    view.setUint32(40, x.length * 2, true);
    x.forEach((v, i) => view.setInt16(44 + 2 * i, Math.round(Math.max(-1, Math.min(1, v)) * 32767), true));
    return view.buffer;
  }

  // Recordings inside a saved track: 16-bit samples as base64.
  function encode(x) {
    const bytes = new Uint8Array(toWav(x), 44);
    let s = "";
    for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(s);
  }
  function decode(text) {
    const s = atob(text), count = Math.min(s.length >> 1, RATE * (MAX_SECONDS + 2));
    const out = new Float32Array(count);
    for (let i = 0; i < count; i++) out[i] = (((s.charCodeAt(2 * i) | (s.charCodeAt(2 * i + 1) << 8)) << 16) >> 16) / 32768;
    return out;
  }

  const api = { RATE, MAX_SECONDS, VOICES, prepare, shape, pitchTrack, toWav, encode, decode };
  root.TranceVoice = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
