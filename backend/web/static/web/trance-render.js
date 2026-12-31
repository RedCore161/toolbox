"use strict";
// Trance studio, export worker: renders a song to WAV faster than real time, off the page's thread.
// In: { song, samples (the vocals), from, to (steps), sampleRate, stems, exact }. Out: { progress } ..., then { blob } or { error }.
// With stems, every channel is rendered by itself (with its effects, before the master) into a ZIP of WAV files.
// exact: the file ends with the last step, faded out, instead of ringing on.

importScripts("trance-engine.js");
const { Engine, CHANNELS } = TranceEngine;
const CHUNK = 1 << 15;
const TAIL = 8; // seconds the echoes may ring on after the last step; silence ends it earlier

function wavHeader(frames, rate) {
  const view = new DataView(new ArrayBuffer(44));
  const text = (offset, s) => [...s].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
  text(0, "RIFF");
  view.setUint32(4, 36 + frames * 4, true);
  text(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 2, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 4, true);
  view.setUint16(32, 4, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, frames * 4, true);
  return new Uint8Array(view.buffer);
}

/** One pass through the song. Returns the parts of a WAV file and how many frames it has. */
function renderPass({ song, samples, from, to, sampleRate, only, frames, exact }, onProgress) {
  const engine = new Engine(sampleRate);
  engine.only = only ?? null;
  // Only the wanted stretch: cut the song behind it, so it stops there.
  engine.setSong(song);
  engine.setSamples(samples);
  const end = engine.starts.indexOf(to);
  engine.setSections(song.sections.slice(0, end));
  engine.play(from);

  const parts = [];
  const l = new Float32Array(CHUNK), r = new Float32Array(CHUNK);
  let skip = engine.latency, count = 0, tail = Math.round(TAIL * sampleRate);
  const expected = Math.round((to - from) * engine.stepLen);
  const limit = exact ? expected : Infinity, fade = 0.4 * sampleRate;
  for (;;) {
    engine.process(l, r, CHUNK);
    const wanted = Math.min(CHUNK - skip, limit - count);
    const pcm = new Int16Array(wanted * 2);
    let peak = 0;
    for (let i = skip, o = 0; o < pcm.length; i++) {
      const gain = Math.min(1, (limit - count - o / 2) / fade);
      const a = Math.max(-1, Math.min(1, l[i])) * gain, b = Math.max(-1, Math.min(1, r[i])) * gain;
      peak = Math.max(peak, Math.abs(a), Math.abs(b));
      pcm[o++] = Math.round(a * 32767);
      pcm[o++] = Math.round(b * 32767);
    }
    skip = 0;
    parts.push(new Uint8Array(pcm.buffer));
    count += pcm.length / 2;
    onProgress(Math.min(1, count / expected));
    if (exact) {
      if (count >= limit) break;
    } else if (frames) { // stems: all as long as the first one, so they line up in any program
      if (count >= frames) break;
    } else if (!engine.playing) {
      tail -= CHUNK;
      if (peak < 0.0005 || tail <= 0) break;
    }
  }
  return { parts, frames: count };
}

const CRC = new Uint32Array(256).map((_, n) => {
  for (let k = 0; k < 8; k++) n = n & 1 ? 0xedb88320 ^ (n >>> 1) : n >>> 1;
  return n;
});
function crc32(parts) {
  let c = 0xffffffff;
  for (const bytes of parts) for (let i = 0; i < bytes.length; i++) c = CRC[(c ^ bytes[i]) & 255] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/** ZIP without compression: entries are { name (ASCII), blob, size, crc }. */
function zip(entries) {
  const out = [], central = [];
  let offset = 0;
  for (const { name, blob, size, crc } of entries) {
    const bytes = new TextEncoder().encode(name);
    const shared = new DataView(new ArrayBuffer(26));
    shared.setUint16(0, 20, true); // version needed
    shared.setUint16(8, 0x5c21, true); // date: 2026-01-01 (time and method stay 0)
    shared.setUint32(10, crc, true);
    shared.setUint32(14, size, true);
    shared.setUint32(18, size, true);
    shared.setUint16(22, bytes.length, true);
    out.push(new Uint8Array([0x50, 0x4b, 3, 4]), shared.buffer, bytes, blob);
    const rest = new DataView(new ArrayBuffer(14));
    rest.setUint32(10, offset, true);
    central.push(new Uint8Array([0x50, 0x4b, 1, 2, 20, 0]), shared.buffer, rest.buffer, bytes);
    offset += 30 + bytes.length + size;
  }
  const length = entries.reduce((sum, e) => sum + 46 + new TextEncoder().encode(e.name).length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, entries.length, true);
  end.setUint16(10, entries.length, true);
  end.setUint32(12, length, true);
  end.setUint32(16, offset, true);
  return new Blob([...out, ...central, end.buffer], { type: "application/zip" });
}

onmessage = ({ data }) => {
  try {
    if (!data.stems) {
      const { parts, frames } = renderPass(data, (progress) => postMessage({ progress }));
      postMessage({ blob: new Blob([wavHeader(frames, data.sampleRate), ...parts], { type: "audio/wav" }) });
      return;
    }
    const solo = CHANNELS.some(({ id }) => data.song.channels[id].solo);
    const wanted = CHANNELS.filter(({ id }) => {
      const c = data.song.channels[id];
      return !c.mute && (!solo || c.solo) && c.volume > 0 && data.song.sections.some((s) => s.cells[id] && c.patterns[s.cells[id].p].notes.length);
    });
    if (!wanted.length) throw new Error("No channel has anything to export.");
    const rate = data.sampleRate;
    const frames = Math.ceil((((data.to - data.from) * 15) / data.song.bpm + 4) * rate);
    const entries = wanted.map(({ id }, i) => {
      const { parts, frames: n } = renderPass({ ...data, only: id, frames }, (p) => postMessage({ progress: (i + p) / wanted.length }));
      const all = [wavHeader(n, rate), ...parts];
      return { name: `${String(i + 1).padStart(2, "0")}-${id}.wav`, blob: new Blob(all), size: 44 + n * 4, crc: crc32(all) };
    });
    postMessage({ blob: zip(entries) });
  } catch (err) {
    postMessage({ error: err.message });
  }
};
