"""HTTP API and page of the live voice agent, for this PC only."""
from __future__ import annotations

import gc
import io
import logging
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

import numpy as np
import soundfile as sf
import soxr
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import audio
from .config import ROOT, Config, Settings
from .engine import SR_IN, SR_OUT, Converter
from .pipeline import Original, Pipeline, Voice, limit

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
VOICES = {"neural": "thorsten", "robot": "thorsten", "female": "kerstin"}
TEST_S = 6
OWN_VOICE_S = 12
OWN_VOICE_MIN_SPEECH_S = 5.0


class SettingsUpdate(BaseModel):
    mode: Literal["neural", "female", "robot", "original"] | None = None
    voice: Literal["thorsten", "own"] | None = None
    input: str | None = None
    output: str | None = None
    monitor: str | None = None
    volume_db: float | None = Field(None, ge=-20, le=20)


class Agent:
    """Owns the models, the settings and the running pipeline."""

    def __init__(self, config: Config, load_converter) -> None:
        self.config = config
        self.settings = Settings.load(config.settings_file)
        self.converter = None
        self.model_error: str | None = None
        self.targets: dict = {}
        self.pipeline: Pipeline | None = None
        self.last_test: dict[str, bytes] = {}
        self.recording = False
        # PortAudio wants to be opened, used and re-initialised from one thread.
        self.audio = ThreadPoolExecutor(1, "audio")
        self.targets_lock = threading.Lock()
        self.record_lock = threading.Lock()
        self._load_converter = load_converter
        threading.Thread(target=self._load, name="models", daemon=True).start()

    def _load(self) -> None:
        try:
            converter = self._load_converter(self.config)
            for name in sorted(set(VOICES.values())):
                self.targets[name] = converter.target(read_mono(ROOT / "voices" / f"{name}.flac"))
            # Full garbage collections walk every object of the models and delay the audio; exempt those.
            gc.collect()
            gc.freeze()
            self.converter = converter
            log.info("models ready")
        except Exception as exc:
            log.exception("loading the models failed")
            self.model_error = str(exc) or repr(exc)

    def close(self) -> None:
        self.audio.submit(self._stop).result()
        self.audio.shutdown()

    # --- voices ---

    def make_voice(self, settings: Settings):
        if settings.mode == "original":
            return Original()
        if self.converter is None:
            raise HTTPException(503, self.model_error or "The models are still loading.")
        name = settings.voice if settings.mode == "neural" else VOICES[settings.mode]
        with self.targets_lock:
            if name == "own" and "own" not in self.targets:
                if not self.config.own_voice.is_file():
                    raise HTTPException(409, "Record your own voice first.")
                self.targets["own"] = self.converter.target(read_mono(self.config.own_voice))
            target = self.targets[name]
        return Voice(self.converter, target, robot=settings.mode == "robot")

    # --- devices (audio thread) ---

    def _pick(self) -> tuple[audio.Device, audio.Device | None, audio.Device | None]:
        s = self.settings
        microphone = self._microphone()
        if s.output:
            output = audio.find("output", s.output)
        else:
            output = audio.virtual_output(audio.devices("output"))
        monitor = audio.find("output", s.monitor) if s.monitor else None
        if output is None and monitor is None:
            raise LookupError("No virtual microphone found. Install VB-CABLE, or choose headphones to listen along.")
        if microphone.virtual and output is not None and output.virtual:
            raise LookupError("Microphone and output are both the virtual cable; choose your real microphone.")
        return microphone, output, monitor

    def _microphone(self) -> audio.Device:
        if self.settings.input:
            return audio.find("input", self.settings.input)
        microphone = audio.default_input(audio.devices("input"))
        if microphone is None:
            raise LookupError("No microphone found.")
        return microphone

    def _start(self, voice) -> None:
        self._stop()
        self._refresh_devices()
        self.pipeline = Pipeline(voice, *self._pick(), self.settings.volume_db)

    def _stop(self) -> None:
        if self.pipeline is not None:
            self.pipeline.stop()
            self.pipeline = None

    def _refresh_devices(self) -> None:
        if self.pipeline is None and not self.recording:
            audio.refresh()

    def _open_recorder(self) -> audio.Recorder:
        recorder = audio.Recorder(self._microphone())
        try:
            recorder.start()
        except Exception:
            recorder.close()
            raise
        return recorder

    # --- actions ---

    def run_audio(self, function, *args):
        """Run on the audio thread; device problems become a readable 409."""
        try:
            return self.audio.submit(function, *args).result()
        except HTTPException:
            raise
        except Exception as exc:
            log.warning("audio: %s", exc)
            raise HTTPException(409, str(exc) or repr(exc)) from exc

    @property
    def running(self) -> bool:
        return self.pipeline is not None and self.pipeline.running

    def start(self) -> None:
        self.run_audio(self._start, self.make_voice(self.settings))

    def stop(self) -> None:
        self.run_audio(self._stop)

    def update(self, change: dict) -> None:
        settings = Settings(**{**self.settings.__dict__, **change})
        pipeline = self.pipeline if self.running else None
        voice = None
        if settings.mode != "original" and (settings.mode, settings.voice) != (self.settings.mode, self.settings.voice):
            if settings.voice == "own" and not self.config.own_voice.is_file():
                raise HTTPException(409, "Record your own voice first.")
        if pipeline and {"mode", "voice"} & change.keys():
            voice = self.make_voice(settings)
        self.settings = settings
        settings.save(self.config.settings_file)
        if pipeline is None:
            return
        pipeline.volume_db = settings.volume_db
        if voice is not None:
            pipeline.change_voice(voice)
        if {"input", "output", "monitor"} & change.keys():
            self.start()

    def record(self, seconds: float) -> np.ndarray:
        with self.record_lock:
            if self.recording:
                raise HTTPException(409, "A recording is already running.")
            self.recording = True
        try:
            recorder = self.run_audio(self._open_recorder)
            try:
                # Collect here, not on the audio thread: switching the live voice off must not wait for this.
                chunks, total = [], 0
                while total < seconds * audio.RATE:
                    chunks.append(recorder.chunks.get(timeout=3))
                    total += len(chunks[-1])
            except queue.Empty:
                raise HTTPException(409, "The microphone delivers no audio.") from None
            finally:
                self.run_audio(recorder.close)
            return np.concatenate(chunks)
        finally:
            self.recording = False

    def test(self) -> None:
        """Record from the microphone and convert it exactly like the live stream, but only for the page."""
        voice = self.make_voice(self.settings)
        source = self.record(TEST_S)
        padded = np.concatenate([source, np.zeros(audio.RATE, dtype=np.float32)])  # flush the look-ahead
        step = audio.RATE // 10
        out = np.concatenate([voice.process(padded[i: i + step]) for i in range(0, len(padded), step)])
        out = limit(out * 10 ** (self.settings.volume_db / 20))
        self.last_test = {"input": wav(source, audio.RATE), "output": wav(out, audio.RATE)}

    def record_own_voice(self) -> float:
        if self.converter is None:
            raise HTTPException(503, self.model_error or "The models are still loading.")
        source = self.record(OWN_VOICE_S)
        speech = self.converter.speech_seconds(soxr.resample(source, audio.RATE, SR_IN))
        if speech < OWN_VOICE_MIN_SPEECH_S:
            raise HTTPException(422, f"Only {speech:.0f} s of speech heard; keep talking for the whole recording.")
        reference = soxr.resample(source, audio.RATE, SR_OUT)
        reference *= 0.1 / (np.sqrt(np.mean(reference**2)) + 1e-6)  # about -20 dB, like the built-in voices
        target = self.converter.target(limit(reference))
        self.config.own_voice.parent.mkdir(parents=True, exist_ok=True)
        self.config.own_voice.write_bytes(wav(limit(reference), SR_OUT))
        with self.targets_lock:
            self.targets["own"] = target
        return speech

    def delete_own_voice(self) -> None:
        with self.targets_lock:
            self.targets.pop("own", None)
        self.config.own_voice.unlink(missing_ok=True)
        if self.settings.voice == "own":
            self.update({"voice": "thorsten"})

    def device_list(self) -> dict:
        def read():
            self._refresh_devices()
            inputs, outputs = audio.devices("input"), audio.devices("output")
            microphone, cable = audio.default_input(inputs), audio.virtual_output(outputs)
            monitor = audio.default_monitor(outputs)
            return {
                # Equal names (two monitors of one model) can't be told apart: list them once.
                "inputs": list(dict.fromkeys(d.name for d in inputs if not d.virtual)),
                "outputs": list(dict.fromkeys(d.name for d in outputs)),
                "monitors": list(dict.fromkeys(d.name for d in outputs if not d.virtual)),
                "default_monitor": monitor.name if monitor else None,
                "default_input": microphone.name if microphone else None,
                "default_output": cable.name if cable else None,
                "teams_device": next((d.name for d in inputs if d.name.lower().startswith("cable output")), None),
            }
        return self.run_audio(read)

    def status(self) -> dict:
        p = self.pipeline
        state = "off"
        if p is not None:
            state = "on" if p.running else "error"
        return {
            "state": state,
            "error": p.error if p else None,
            "models": "ready" if self.converter else "error" if self.model_error else "loading",
            "model_error": self.model_error,
            "settings": self.settings.__dict__,
            "own_voice": self.config.own_voice.is_file(),
            "recording": self.recording,
            "live": None if state != "on" else {
                "level_in": round(p.level_in, 1),
                "level_out": round(p.level_out, 1),
                "speech": bool(p.voice.active),
                "inference_ms": round(p.voice.inference_ms),
                "latency_ms": p.latency_ms,
                "underruns": p.underruns,
                "dropped": p.dropped,
            },
        }


def read_mono(path: Path) -> np.ndarray:
    data, rate = sf.read(path, dtype="float32", always_2d=True)
    return soxr.resample(data.mean(axis=1), rate, SR_OUT)


def wav(samples: np.ndarray, rate: int) -> bytes:
    buffer = io.BytesIO()
    sf.write(buffer, np.clip(samples, -1, 1), rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def load_converter(config: Config) -> Converter:
    return Converter(config.model_dir, config.device)


def create_app(config: Config, load=load_converter) -> FastAPI:
    agent = Agent(config, load)
    app = FastAPI(title="toolbox-voice-agent", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.agent = agent
    app.router.on_shutdown.append(agent.close)

    # Any website can send requests to 127.0.0.1. Fixed host names stop DNS rebinding, and the custom
    # header can't be sent cross-origin without a CORS preflight, which this app never answers.
    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD") and request.headers.get("x-toolbox") != "1":
            return JSONResponse({"detail": "missing X-Toolbox header"}, 403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/status")
    def status():
        return agent.status()

    @app.get("/api/devices")
    def device_list():
        return agent.device_list()

    @app.put("/api/settings")
    def settings(change: SettingsUpdate):
        agent.update(change.model_dump(exclude_unset=True))
        return agent.status()

    @app.post("/api/start")
    def start():
        agent.start()
        return agent.status()

    @app.post("/api/stop")
    def stop():
        agent.stop()
        return agent.status()

    @app.post("/api/test")
    def test():
        agent.test()
        return {"seconds": TEST_S}

    @app.get("/api/test/{which}.wav")
    def test_audio(which: Literal["input", "output"]):
        if which not in agent.last_test:
            raise HTTPException(404, "no test recording yet")
        return Response(agent.last_test[which], media_type="audio/wav")

    @app.post("/api/own-voice")
    def record_own_voice():
        return {"speech_s": round(agent.record_own_voice(), 1)}

    @app.delete("/api/own-voice")
    def delete_own_voice():
        agent.delete_own_voice()
        return agent.status()

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
