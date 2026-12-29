"""Audio devices (WASAPI through PortAudio): list them, record, play."""
from __future__ import annotations

import queue
import threading
from dataclasses import dataclass

import numpy as np
import sounddevice as sd

RATE = 48_000  # Windows' usual shared-mode rate; auto_convert handles devices that use another one
CHUNK = RATE // 100
VIRTUAL_OUTPUT = "cable input"  # the playback side of VB-CABLE; apps see its other end as "CABLE Output"


@dataclass(frozen=True)
class Device:
    index: int
    name: str
    default: bool

    @property
    def virtual(self) -> bool:
        return self.name.lower().startswith("cable")


def _wasapi() -> dict:
    for api in sd.query_hostapis():
        if "WASAPI" in api["name"]:
            return api
    raise RuntimeError("Windows audio (WASAPI) is not available")


def refresh() -> None:
    """PortAudio lists devices once, at start-up. Only call this while no stream is open."""
    sd._terminate()
    sd._initialize()


def devices(kind: str) -> list[Device]:
    """kind: "input" or "output"."""
    api = _wasapi()
    found = []
    for index in api["devices"]:
        info = sd.query_devices(index)
        if info[f"max_{kind}_channels"] > 0:
            found.append(Device(index, info["name"], index == api[f"default_{kind}_device"]))
    return found


def find(kind: str, name: str) -> Device:
    for device in devices(kind):
        if device.name == name:
            return device
    raise LookupError(f"{name} is not connected")


def default_input(inputs: list[Device]) -> Device | None:
    """The USB microphone if there is one. Never the virtual cable: that would feed the output back in."""
    real = [d for d in inputs if not d.virtual]
    usb = [d for d in real if "usb" in d.name.lower()]
    default = [d for d in real if d.default]
    return next(iter(usb + default + real), None)


def virtual_output(outputs: list[Device]) -> Device | None:
    return next((d for d in outputs if d.name.lower().startswith(VIRTUAL_OUTPUT)), None)


def default_monitor(outputs: list[Device]) -> Device | None:
    """Where the user normally hears sound. Not the cable, even if its setup made it the Windows default."""
    real = [d for d in outputs if not d.virtual]
    return next((d for d in real if d.default), real[0] if real else None)


class Recorder:
    """Delivers mono float32 chunks at RATE through a queue."""

    def __init__(self, device: Device) -> None:
        self.chunks: queue.Queue[np.ndarray] = queue.Queue()
        self.stream = sd.InputStream(device=device.index, samplerate=RATE, channels=1, blocksize=CHUNK,
                                     dtype="float32", latency="low", callback=self._callback,
                                     extra_settings=sd.WasapiSettings(auto_convert=True))

    def _callback(self, data, frames, time, status) -> None:
        self.chunks.put(data[:, 0].copy())

    def start(self) -> None:
        self.stream.start()

    def close(self) -> None:
        self.stream.close()


def is_quiet(samples: np.ndarray) -> bool:
    return float(np.abs(samples).max(initial=0)) < 1e-3


class Buffer:
    """Between the converter, which writes whole blocks, and a sound card, which reads 10 ms at a time.

    `margin` samples stay in reserve. It has to cover a whole inference, not just its jitter: pauses are
    passed on immediately, and the first block of speech after one arrives later by its inference time. Microphone and output run on
    different clocks: a surplus is dropped in pauses, a shortage refills the reserve. A shortage within a
    pause only makes the pause longer (typically the first word after one, when the GPU has clocked down).
    """

    def __init__(self, margin: int, slack: int) -> None:
        self.margin, self.slack = margin, slack
        self.lock = threading.Lock()
        self.data = np.zeros(0, dtype=np.float32)
        self.playing = False
        self.quiet = True  # the last thing played was silence
        self.underruns = 0

    def write(self, samples: np.ndarray) -> None:
        with self.lock:
            if not self.playing:
                rest = self.data[: self.margin]
                self.data = np.concatenate([rest, np.zeros(self.margin - len(rest), dtype=np.float32)])
                self.playing = True
            surplus = len(self.data) - self.margin - self.slack
            if surplus > 0 and (is_quiet(samples) or surplus > RATE // 2):
                self.data = self.data[surplus:]
            self.data = np.concatenate([self.data, samples])

    def restart(self, margin: int) -> None:
        """For a new voice: the gap until its first block is intended, so it is not an underrun."""
        with self.lock:
            self.margin = margin
            self.playing = False

    def read(self, count: int) -> np.ndarray:
        with self.lock:
            out, self.data = self.data[:count], self.data[count:]
            if len(out):
                self.quiet = is_quiet(out)
            if len(out) < count:
                if self.playing and not self.quiet:
                    self.underruns += 1
                    self.playing = False
                out = np.concatenate([out, np.zeros(count - len(out), dtype=np.float32)])
            return out

    @property
    def seconds(self) -> float:
        return len(self.data) / RATE


class Player:
    def __init__(self, device: Device, margin: int) -> None:
        self.buffer = Buffer(margin, slack=int(0.03 * RATE))
        channels = min(2, sd.query_devices(device.index)["max_output_channels"])
        self.stream = sd.OutputStream(device=device.index, samplerate=RATE, channels=channels, blocksize=CHUNK,
                                      dtype="float32", latency="low", callback=self._callback,
                                      extra_settings=sd.WasapiSettings(auto_convert=True))

    def _callback(self, out, frames, time, status) -> None:
        out[:] = self.buffer.read(frames)[:, None]

    def start(self) -> None:
        self.stream.start()

    def close(self) -> None:
        self.stream.close()
