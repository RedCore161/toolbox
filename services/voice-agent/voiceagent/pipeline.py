"""Microphone -> voice -> virtual microphone, in a background thread."""
from __future__ import annotations

import logging
import queue
import threading
import time

import numpy as np
import soxr

from .audio import RATE, Device, Player, Recorder
from .engine import SR_IN, SR_OUT, U_IN, Converter, Session, Target, Timing
from .robot import Robot

log = logging.getLogger(__name__)
MAX_BACKLOG_S = 0.8  # input older than this is dropped, so a hiccup doesn't delay the rest of the call
NO_AUDIO_S = 3.0


class Voice:
    """Converts a stream at RATE to the target voice; any chunk size in, whole blocks out."""

    reserve = int(0.15 * RATE)  # an inference takes 80 ms on an RTX 3090, 140 ms at worst

    def __init__(self, converter: Converter, target: Target, robot: bool = False, timing: Timing = Timing()) -> None:
        self.session = Session(converter, target, timing)
        self.robot = Robot(SR_OUT) if robot else None
        self.block = timing.block * U_IN
        self.down = soxr.ResampleStream(RATE, SR_IN, 1, dtype="float32")
        self.up = soxr.ResampleStream(SR_OUT, RATE, 1, dtype="float32")
        self.pending = np.zeros(0, dtype=np.float32)
        self.inference_ms = 0.0
        self.latency_ms = timing.algorithmic_ms + (30 if robot else 0)

    @property
    def active(self) -> bool:
        return self.session.active

    def process(self, chunk: np.ndarray) -> np.ndarray:
        self.pending = np.concatenate([self.pending, self.down.resample_chunk(chunk)])
        done = [np.zeros(0, dtype=np.float32)]
        while len(self.pending) >= self.block:
            block, self.pending = self.pending[: self.block], self.pending[self.block:]
            started = time.perf_counter()
            out = self.session.process(block)
            if self.robot:
                out = self.robot.process(out)
            if self.session.active:
                self.inference_ms += 0.2 * ((time.perf_counter() - started) * 1000 - self.inference_ms)
            done.append(self.up.resample_chunk(out))
        return np.concatenate(done)


class Original:
    """The unchanged microphone, to switch back within a call without changing the device in Teams."""

    reserve = int(0.04 * RATE)
    inference_ms = 0.0
    latency_ms = 10
    active = True

    def process(self, chunk: np.ndarray) -> np.ndarray:
        return chunk


def limit(audio: np.ndarray) -> np.ndarray:
    """Transparent below 0.8, bends peaks above it instead of clipping them."""
    over = np.abs(audio) > 0.8
    if over.any():
        audio = audio.copy()
        audio[over] = np.sign(audio[over]) * (0.8 + 0.19 * np.tanh((np.abs(audio[over]) - 0.8) / 0.19))
    return audio


def db(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(np.square(x, dtype=np.float64))) + 1e-5)) if len(x) else -100.0


class Pipeline:
    def __init__(self, voice, microphone: Device, output: Device | None, monitor: Device | None,
                 volume_db: float) -> None:
        self.voice = voice
        self.volume_db = volume_db
        self.error: str | None = None
        self.level_in = self.level_out = -100.0
        self.dropped = 0
        self._stop = threading.Event()
        self.players: list[Player] = []
        self.recorder = Recorder(microphone)
        try:
            for device in (output, monitor):
                if device is not None:
                    self.players.append(Player(device, voice.reserve))
            for stream in (*self.players, self.recorder):
                stream.start()
        except Exception:
            self._close()
            raise
        self.thread = threading.Thread(target=self._run, name="pipeline", daemon=True)
        self.thread.start()

    @property
    def running(self) -> bool:
        return self.thread.is_alive()

    @property
    def underruns(self) -> int:
        return self.players[0].buffer.underruns

    @property
    def latency_ms(self) -> int:
        """Estimate from speaking to the virtual microphone; Teams and the network come on top."""
        devices = self.recorder.stream.latency + self.players[0].stream.latency
        # The reserve is built up while nothing is computed, so it already contains the inference time.
        waiting = max(self.voice.inference_ms, 1000 * self.voice.reserve / RATE)
        return round(self.voice.latency_ms + waiting + 1000 * devices)

    def change_voice(self, voice) -> None:
        self.voice = voice
        for player in self.players:
            player.buffer.restart(voice.reserve)

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(5)
        self._close()

    def _close(self) -> None:
        for stream in (self.recorder, *self.players):
            stream.close()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    chunk = self.recorder.chunks.get(timeout=NO_AUDIO_S)
                except queue.Empty:
                    raise RuntimeError("the microphone stopped delivering audio") from None
                chunks = [chunk]
                while not self.recorder.chunks.empty():
                    chunks.append(self.recorder.chunks.get_nowait())
                audio = np.concatenate(chunks)
                if len(audio) > MAX_BACKLOG_S * RATE:
                    self.dropped += 1
                    audio = audio[-int(0.1 * RATE):]
                self.level_in = db(audio)
                out = self.voice.process(audio)
                if len(out):
                    out = limit(out * 10 ** (self.volume_db / 20))
                    self.level_out = db(out)
                    for player in self.players:
                        player.buffer.write(out)
        except Exception as exc:
            log.exception("live voice stopped")
            self.error = str(exc) or repr(exc)
