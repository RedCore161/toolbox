"""Robot voice: a streaming LPC vocoder. Keeps the vocal-tract filter (so words stay intelligible) and
replaces the voice source with a constant-pitch buzz, which removes intonation and everything personal in it."""
from __future__ import annotations

import numpy as np
from scipy.linalg import solve_toeplitz
from scipy.signal import lfilter


class Robot:
    def __init__(self, sample_rate: int, pitch_hz: float = 95.0, order: int = 26) -> None:
        self.sr, self.pitch, self.order = sample_rate, pitch_hz, order
        self.hop = sample_rate // 100
        self.size = 3 * self.hop  # 30 ms frames every 10 ms
        window = np.hanning(self.size + 1)[:-1]
        self.window = window
        self.norm = 1.0 / 1.5  # sum of the overlapping Hann windows
        self.input = np.zeros(self.size - self.hop)
        self.output = np.zeros(self.size)
        self.ready = np.zeros(self.hop)  # frames and blocks don't line up: one hop in reserve, always enough
        self.clock = 0
        self.last = 0.0
        self.rng = np.random.default_rng(0)

    def process(self, block: np.ndarray) -> np.ndarray:
        """Returns as many samples as it gets; delays the signal by 30 ms."""
        self.input = np.concatenate([self.input, block.astype(np.float64)])
        done = []
        while len(self.input) >= self.size:
            done.append(self._frame(self.input[: self.size]))
            self.input = self.input[self.hop:]
        self.ready = np.concatenate([self.ready, *done])
        out, self.ready = self.ready[: len(block)], self.ready[len(block):]
        return out.astype(np.float32)

    def _frame(self, x: np.ndarray) -> np.ndarray:
        start, self.clock = self.clock, self.clock + self.hop
        energy = float(np.sqrt(np.mean(x**2)))
        frame = np.zeros(self.size)
        if energy > 1e-4:
            emphasized = np.append(x[0], x[1:] - 0.95 * x[:-1]) * self.window
            spectrum = np.fft.rfft(emphasized, 2 * self.size)
            r = np.fft.irfft(np.abs(spectrum) ** 2)[: self.order + 1]
            r[0] = r[0] * 1.0001 + 1e-9
            lpc = np.concatenate([[1.0], -solve_toeplitz(r[:-1], r[1:])])
            source = self._source(start, self._voicing(x))
            frame = lfilter([1.0], lpc, source)
            frame = lfilter([1.0], [1.0, -0.95], frame)
            frame *= energy / (np.sqrt(np.mean(frame**2)) + 1e-9)
        self.output += frame * self.window * self.norm
        out = self.output[: self.hop].copy()
        self.output = np.concatenate([self.output[self.hop:], np.zeros(self.hop)])
        return out

    def _voicing(self, x: np.ndarray) -> float:
        """0 = noise (s, f, sch), 1 = voiced: peak of the autocorrelation at possible pitch periods, 70-400 Hz."""
        x = x - x.mean()
        spectrum = np.fft.rfft(x, 2 * self.size)
        r = np.fft.irfft(np.abs(spectrum) ** 2)
        lags = np.arange(self.sr // 400, min(self.sr // 70, self.size - self.hop))
        peak = np.max(r[lags] * self.size / (self.size - lags)) / (r[0] + 1e-12)
        return float(np.clip((peak - 0.3) / 0.3, 0.0, 1.0))

    def _source(self, start: int, voicing: float) -> np.ndarray:
        # Phase comes from the absolute position, so overlapping frames share one continuous buzz.
        n = np.arange(start, start + self.size)
        phase = (n * self.pitch / self.sr) % 1.0
        pulses = (phase < self.pitch / self.sr).astype(float) * np.sqrt(self.sr / self.pitch)
        return voicing * pulses + (1.0 - voicing) * self.rng.standard_normal(self.size)
